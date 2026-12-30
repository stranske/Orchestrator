"""A hollow-test finding reaches the agent working the PR (owner decision 2026-12-17).

ORCH-ANCHOR: shadow-hollow-route and shadow-open-first. Measured before this change (production
Brain): 81 PRs carried a shadow deliberate-break row, 63 FAILed, 0 were followed by a later head
passing that break, 56 merged; the first FAIL of 57 of the 63 was observed after the merge.
"""

from __future__ import annotations

import os
import subprocess
from contextlib import contextmanager

import pytest

import capabilities
import feedback
import keepalive_outcomes
import provision
import runtime_ac
import runtime_ac_gate as gate
import runtime_ac_hollow as hollow


@pytest.fixture(autouse=True)
def _runtime_ac_restored(monkeypatch):
    """These tests cover the check as it runs when restored; its retirement (2026-12-30) has its own
    file, test_runtime_ac_checks_retired.py."""
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, "runtime-ac-checks", raising=False)


EXECUTABLE_BODY = """## Tasks
- [ ] Do the thing.
## Acceptance Criteria
- Named test: `tests/test_example.py::test_one`.
"""
BREAK_CMD = (
    "python3 -B /m/local_verify.py --worktree /w --base-ref b --test-cmd "
    "'python3 -m pytest -p no:cov tests/test_x.py::test_a tests/test_x.py::test_b'"
)


def _break(verdict="FAIL_HOLLOW", rid="AC2-BREAK"):
    status = "PASS" if verdict == "PASS" else "FAIL"
    return {
        "id": rid,
        "type": "deliberate_break",
        "status": status,
        "command": BREAK_CMD,
        "returncode": 0 if status == "PASS" else 1,
        "reason": (
            "candidate tests still pass against the base implementation"
            if verdict == "FAIL_HOLLOW"
            else None
        ),
        "deliberate_break_result": {"verdict": verdict, "error": None, "green": {}},
    }


def _pr(number, head, *, state="OPEN", labels=("agent:codex", "agents:keepalive")):
    return {
        "number": number,
        "state": state,
        "title": "Delivery",
        "body": f"Closes #{number}",
        "headRefName": f"codex/issue-{number}",
        "headRefOid": head,
        "labels": [{"name": name} for name in labels],
        "author": {"login": "stranske"},
        "createdAt": "2026-12-15T10:00:00Z",
        "updatedAt": "2026-12-15T10:00:00Z",
        **({"mergedAt": "2026-12-15T12:00:00Z"} if state == "MERGED" else {}),
    }


@pytest.fixture
def private_state(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(gate, "_worktree_interpreter", lambda _worktree, **_k: "python3")
    monkeypatch.delenv(hollow.ENV_SWITCH, raising=False)
    monkeypatch.delenv("ORCH_RUNTIME_AC_ALLOW_COMMANDS", raising=False)
    with feedback._conn():
        pass
    return tmp_path


class Bodies:
    """A PR body store standing in for GitHub."""

    def __init__(self, body="Closes #1"):
        self.body, self.writes, self.reads = body, 0, 0

    def read(self, _repo, _number):
        self.reads += 1
        return self.body

    def write(self, _repo, _number, body):
        self.writes += 1
        self.body = body
        return True


def _route_kw(store: Bodies, pr: dict) -> dict:
    """Route kwargs with live target fields matching the PR under test."""
    return {
        "read_body": store.read,
        "write_body": store.write,
        "read_target": lambda _repo, _number, live=pr: live,
    }


# --- what is hollow, and who gets it -------------------------------------------------------------


def test_hollow_checks_read_the_verdict_and_name_the_breaks_tests():
    evidence = gate._check_evidence([_break(), _break("PASS", rid="AC3-BREAK")], "/w")
    (found,) = hollow.hollow_checks(evidence)
    assert found == {
        "id": "AC2-BREAK",
        "nodes": ["tests/test_x.py::test_a", "tests/test_x.py::test_b"],
    }
    # Evidence stored before break_verdict existed is read from local_verify's own reason.
    legacy = [dict(evidence[0], break_verdict=None)]
    assert [c["id"] for c in hollow.hollow_checks(legacy)] == ["AC2-BREAK"]
    assert hollow.hollow_checks(None) == [] and hollow.hollow_checks([]) == []
    assert hollow.break_nodes("not a local_verify command") == []


def test_only_an_open_pr_keepalive_works_is_routed():
    assert hollow.route_target(_pr(1, "h")) is None
    assert hollow.route_target(_pr(1, "h", state="MERGED")) == "not_open"
    assert hollow.route_target(_pr(1, "h", labels=("agent:codex",))) == "not_keepalive"
    assert hollow.route_target(_pr(1, "h", labels=("agents:keepalive",))) == "not_keepalive"
    stood = ("agent:codex", "agents:keepalive", "agents:paused")
    assert hollow.route_target(_pr(1, "h", labels=stood)) == "stood_down"


def test_route_posts_one_checkbox_per_hollow_check_and_never_twice(private_state):
    store = Bodies("Closes #1\n\n## Tasks\n- [x] done")
    evidence = gate._check_evidence([_break()], "/w")
    pr = _pr(1, "a" * 40)
    kw = {**_route_kw(store, pr), "now": 100}
    assert hollow.route("o/r", pr, evidence, **kw) == "routed"
    assert store.body.startswith("Closes #1\n\n## Tasks\n- [x] done\n\n")
    assert "<!-- runtime-ac:hollow-task v1 check=AC2-BREAK head=aaaaaaaaaaaa -->" in store.body
    assert "- [ ] Strengthen the tests" in store.body
    assert "`tests/test_x.py::test_a`" in store.body
    (row,) = hollow.records()
    assert row["target"] == "o/r#1" and row["check_ids"] == ["AC2-BREAK"] and row["ts"] == 100
    # Idempotent on the LIVE body's marker: no second checkbox, no second record.
    assert hollow.route("o/r", pr, evidence, **kw) == "already_routed"
    assert store.writes == 1 and len(hollow.records()) == 1
    # A lost update (keepalive rewrote the body without it) is routed again.
    store.body = "Closes #1"
    assert hollow.route("o/r", pr, evidence, **kw) == "routed"
    # A second hollow check on the same PR gets its own checkbox.
    two = gate._check_evidence([_break(), _break(rid="AC4-BREAK")], "/w")
    assert hollow.route("o/r", pr, two, **kw) == "routed"
    assert store.body.count("check=AC4-BREAK") == 1 and store.body.count("check=AC2-BREAK") == 1


def test_route_outcomes_when_nothing_or_no_one_can_be_reached(private_state):
    evidence = gate._check_evidence([_break()], "/w")
    passed = gate._check_evidence([_break("PASS")], "/w")
    store = Bodies()
    no_hollow_pr = _pr(1, "h")
    merged_pr = _pr(1, "h", state="MERGED")
    kw_open = _route_kw(store, no_hollow_pr)
    assert hollow.route("o/r", no_hollow_pr, passed, **kw_open) == "no_hollow"
    assert hollow.route("o/r", merged_pr, evidence, **_route_kw(store, merged_pr)) == "not_open"
    assert store.reads == 0  # nothing hollow or nobody to reach: no GitHub read
    unread = {**_route_kw(store, no_hollow_pr), "read_body": lambda *_: None}
    assert hollow.route("o/r", no_hollow_pr, evidence, **unread) == "body_unread"
    failed = {**_route_kw(store, no_hollow_pr), "write_body": lambda *_: False}
    assert hollow.route("o/r", no_hollow_pr, evidence, **failed) == "edit_failed"
    assert hollow.route("o/r", no_hollow_pr, evidence, dry_run=True, **kw_open) == "dry_run"
    assert hollow.records() == [] and store.writes == 0


# --- the ingest routes, and gives open PRs the slots first ---------------------------------------


@pytest.fixture
def ingest_env(private_state, monkeypatch):
    checkout = private_state / "checkout"
    checkout.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "init", "-q", str(checkout)], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(checkout), "-c", "user.name=T", "-c", "user.email=t@e.invalid"]
        + ["commit", "--allow-empty", "-qm", "i"],
        check=True,
        env=env,
    )
    head = subprocess.check_output(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True, env=env
    ).strip()
    calls = []

    @contextmanager
    def provider(target, _head):
        calls.append(target)
        yield str(checkout)

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", provider, raising=False)
    monkeypatch.setattr(keepalive_outcomes, "_gh_throttle", lambda _: None)
    monkeypatch.setattr(
        runtime_ac,
        "run_verification",
        lambda *_a, **_k: {"gate": {"verdict": "FAIL"}, "check_results": [_break()]},
    )
    monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")
    return private_state, head, calls


def test_ingest_routes_a_hollow_head_once_and_reroutes_a_lost_edit(ingest_env, monkeypatch):
    tmp, head, calls = ingest_env
    monkeypatch.setenv(gate.SHADOW_BUDGET_FLAG, "5")
    store = Bodies()
    kwargs = {
        "_pr_fetch_fn": lambda *_: [_pr(50, head), _pr(51, head, labels=("agent:codex",))],
        "_issue_fetch_fn": lambda *_: EXECUTABLE_BODY,
        "_spec_dir": tmp / "specs",
        "_hollow_body_fns": (store.read, store.write),
    }
    first = keepalive_outcomes.ingest_keepalive_outcomes(["o/r"], **kwargs)
    assert sorted(calls) == ["o/r#50", "o/r#51"]
    assert first["runtime_ac_hollow_tasks"] == {
        **{key: 0 for key in hollow.ROUTE_OUTCOMES},
        "routed": 1,
        "not_keepalive": 1,
    }
    assert store.writes == 1 and "check=AC2-BREAK" in store.body
    # Next ingest: the head is not run again, and its stored evidence finds the marker.
    second = keepalive_outcomes.ingest_keepalive_outcomes(["o/r"], **kwargs)
    assert len(calls) == 2
    assert second["runtime_ac_hollow_tasks"]["already_routed"] == 1
    assert second["runtime_ac_hollow_tasks"]["routed"] == 0
    # Keepalive rewrote the body without the checkbox: routed again from the stored evidence.
    store.body = "Closes #50"
    third = keepalive_outcomes.ingest_keepalive_outcomes(["o/r"], **kwargs)
    assert third["runtime_ac_hollow_tasks"]["routed"] == 1 and store.writes == 2
    # Kill switch: no read, no write, and the skipped calls are counted, never silent.
    monkeypatch.setenv(hollow.ENV_SWITCH, "0")
    store.body, reads = "Closes #50", store.reads
    off = keepalive_outcomes.ingest_keepalive_outcomes(["o/r"], **kwargs)
    assert store.reads == reads and store.writes == 2
    assert off["runtime_ac_hollow_tasks"]["switched_off"] == 2


def test_every_route_call_is_counted_so_zero_routed_says_why(ingest_env, monkeypatch):
    """The ingest's counts sum to the route calls: a head with no hollow finding and a closed PR are
    counted as `no_hollow` and `not_open`, so `routed 0` names its cause (2026-12-19: two ingests
    called the route 44 and 48 times and printed all zeros)."""
    tmp, head, calls = ingest_env
    monkeypatch.setenv(gate.SHADOW_BUDGET_FLAG, "5")
    monkeypatch.setattr(
        runtime_ac,
        "run_verification",
        lambda *_a, **_k: {"gate": {"verdict": "PASS"}, "check_results": [_break("PASS")]},
    )
    store = Bodies()
    gh_stub = {
        "_closure_context_fn": lambda *_a: "",
        "_policy_at_dispatch_fn": lambda *_a: None,
        "_revert_fn": lambda _pr: (False, ""),
    }
    out = keepalive_outcomes.ingest_keepalive_outcomes(
        ["o/r"],
        _pr_fetch_fn=lambda *_: [_pr(60, head), _pr(61, head, state="MERGED")],
        _issue_fetch_fn=lambda *_: EXECUTABLE_BODY,
        _spec_dir=tmp / "specs",
        _hollow_body_fns=(store.read, store.write),
        **gh_stub,
    )
    counts = out["runtime_ac_hollow_tasks"]
    assert sorted(calls) == ["o/r#60", "o/r#61"]
    assert counts == {**{key: 0 for key in hollow.ROUTE_OUTCOMES}, "no_hollow": 2}
    assert sum(counts.values()) == len(calls)
    assert store.reads == 0 and store.writes == 0
    # A hollow head on a PR that is no longer open: counted as `not_open`, nothing read or written.
    monkeypatch.setattr(
        runtime_ac,
        "run_verification",
        lambda *_a, **_k: {"gate": {"verdict": "FAIL"}, "check_results": [_break()]},
    )
    closed = keepalive_outcomes.ingest_keepalive_outcomes(
        ["o/r"],
        _pr_fetch_fn=lambda *_: [_pr(62, head, state="MERGED")],
        _issue_fetch_fn=lambda *_: EXECUTABLE_BODY,
        _spec_dir=tmp / "specs",
        _hollow_body_fns=(store.read, store.write),
        **gh_stub,
    )
    assert closed["runtime_ac_hollow_tasks"]["not_open"] == 1
    assert store.reads == 0 and store.writes == 0


def test_an_offline_ingest_reads_and_writes_no_pr_body(ingest_env, monkeypatch):
    tmp, head, _calls = ingest_env
    monkeypatch.setattr(hollow, "live_body", lambda *_: pytest.fail("live read offline"))
    monkeypatch.setattr(hollow, "patch_body", lambda *_: pytest.fail("live write offline"))
    out = keepalive_outcomes.ingest_keepalive_outcomes(
        ["o/r"],
        _pr_fetch_fn=lambda *_: [_pr(52, head)],
        _issue_fetch_fn=lambda *_: EXECUTABLE_BODY,
        _spec_dir=tmp / "specs",
    )
    assert out["runtime_ac_hollow_tasks"]["body_unread"] == 1


def test_open_prs_take_the_slots_before_closed_ones(ingest_env, monkeypatch):
    tmp, head, calls = ingest_env
    monkeypatch.setenv(gate.SHADOW_BUDGET_FLAG, "1")
    store = Bodies()
    out = keepalive_outcomes.ingest_keepalive_outcomes(
        ["o/r"],
        # The merged PR is listed first, as `gh pr list` often does.
        _pr_fetch_fn=lambda *_: [_pr(60, head, state="MERGED"), _pr(61, head)],
        _issue_fetch_fn=lambda *_: EXECUTABLE_BODY,
        _spec_dir=tmp / "specs",
        _hollow_body_fns=(store.read, store.write),
        _closure_context_fn=lambda *_a: "",
        _policy_at_dispatch_fn=lambda *_a: None,
        _revert_fn=lambda _pr: (False, ""),
    )
    assert calls == ["o/r#61"]
    assert out["runtime_ac_shadow_slots"]["used"] == 1
    assert out["runtime_ac_shadow_slots"]["refused_for_budget"] == 1
    reasons = {(r["target"], r["terminal_reason"]) for r in feedback.runtime_ac_gate_events()}
    # The closed PR is still observed, after: its observation is recorded, not dropped.
    assert ("o/r#60", "shadow_execution_budget") in reasons


# --- the pass number -----------------------------------------------------------------------------


def _executed(target, head, ts, rows):
    return {
        "shadow_only": True,
        "gate_status": "executed",
        "target": target,
        "observed_head_sha": head,
        "created_ts": ts,
        "audit_evidence": gate._check_evidence(rows, "/w"),
    }


def _routed(target, head, ts, ids=("AC2-BREAK",)):
    hollow._append(
        {"kind": "routed", "ts": ts, "target": target, "head": head, "check_ids": list(ids)}
    )


def test_report_counts_a_pr_strengthened_only_by_a_later_head_or_the_merge(private_state):
    zero = hollow.report(events=[], post_merge=[], now=1000)
    assert zero["routed"] == 0 and zero["strengthened"] == [] and zero["sample"] == 0
    line = hollow.format_report(zero)
    assert "routed 0; strengthened 0 of 0" in line and "condition not met: 0 of 10" in line

    a, b = "a" * 40, "b" * 40
    for n, ts in ((1, 10), (2, 20), (3, 30), (4, 40), (5, 50)):
        _routed(f"o/r#{n}", a, ts)
    _routed("o/r#1", b, 60)  # a second routing of the same PR is not a second sample
    events = [
        _executed("o/r#1", b, 15, [_break("PASS")]),  # later head passes the same break
        _executed("o/r#2", a, 25, [_break("PASS")]),  # same head: not a strengthening
        _executed("o/r#3", b, 25, [_break("PASS")]),  # before the routing (ts 30): not counted
        _executed("o/r#4", b, 45, [_break("PASS", rid="AC9-BREAK")]),  # another check
    ]
    merged = [
        {
            "pr": "o/r#5",
            "result": "PASS",
            "created_ts": 55,
            "check_evidence": events[0]["audit_evidence"],
        }
    ]
    out = hollow.report(events=events, post_merge=merged, now=1000)
    assert out["routed"] == 5 and out["sample"] == 5
    assert out["strengthened"] == ["o/r#1", "o/r#5"]
    assert out["not_strengthened"] == ["o/r#2", "o/r#3", "o/r#4"]
    assert not out["condition_met"]
    assert "strengthened 2 of 5" in hollow.format_report(out)
    # The sample is the FIRST ten routed PRs.
    for n in range(6, 16):
        _routed(f"o/r#{n}", a, 100 + n)
    full = hollow.report(events=events, post_merge=merged, now=1000)
    assert full["routed"] == 15 and full["sample"] == 10 and full["condition_met"]
    assert "condition not met" not in hollow.format_report(full)


def test_kill_switch():
    assert hollow.enabled({})
    assert not hollow.enabled({hollow.ENV_SWITCH: "0"})


# --- review follow-ups (CodeRabbit on #1900) -----------------------------------------------------


def test_route_reads_live_target_labels_and_state_not_the_list_snapshot(private_state):
    """Regression (#2004): gh pr list can be minutes old when shadow routing runs."""
    store = Bodies("Closes #1")
    evidence = gate._check_evidence([_break()], "/w")
    snapshot = _pr(1, "a" * 40)
    merged_live = _pr(1, "a" * 40, state="MERGED")
    kw = {
        **_route_kw(store, snapshot),
        "read_target": lambda _repo, _number: merged_live,
    }
    assert hollow.route("o/r", snapshot, evidence, **kw) == "not_open"
    assert store.reads == 0 and store.writes == 0 and hollow.records() == []

    paused_live = _pr(
        1,
        "a" * 40,
        labels=("agent:codex", "agents:keepalive", "agents:paused"),
    )
    kw["read_target"] = lambda _repo, _number: paused_live
    assert hollow.route("o/r", snapshot, evidence, **kw) == "stood_down"
    assert store.writes == 0

    moved_live = _pr(1, "b" * 40)
    kw["read_target"] = lambda _repo, _number: moved_live
    assert hollow.route("o/r", snapshot, evidence, **kw) == "head_moved"
    assert store.writes == 0


def test_a_box_ticked_on_an_earlier_head_is_reopened_when_the_new_head_is_still_hollow(
    private_state,
):
    store = Bodies("Closes #1")
    evidence = gate._check_evidence([_break()], "/w")
    head_a = _pr(1, "a" * 40)
    head_b = _pr(1, "b" * 40)
    head_c = _pr(1, "c" * 40)
    assert hollow.route("o/r", head_a, evidence, now=1, **_route_kw(store, head_a)) == "routed"
    store.body = store.body.replace("- [ ] Strengthen", "- [x] Strengthen")
    # The same head, ticked: nothing new can be said about it.
    assert (
        hollow.route("o/r", head_a, evidence, now=2, **_route_kw(store, head_a)) == "already_routed"
    )
    # A later head still hollow on the same check: the ticked task is reopened in place.
    assert hollow.route("o/r", head_b, evidence, now=3, **_route_kw(store, head_b)) == "routed"
    assert store.body.count("check=AC2-BREAK") == 1
    assert "head=bbbbbbbbbbbb" in store.body and "head=aaaaaaaaaaaa" not in store.body
    assert "- [ ] Strengthen" in store.body and "- [x]" not in store.body
    assert store.body.startswith("Closes #1\n\n")
    assert hollow.records()[-1]["reopened"] == ["AC2-BREAK"]
    # An open task covers any later head: no second checkbox.
    assert (
        hollow.route("o/r", head_c, evidence, now=4, **_route_kw(store, head_c)) == "already_routed"
    )


def test_a_routed_pr_whose_record_was_lost_is_recorded_from_its_marker(private_state):
    store = Bodies("Closes #1")
    evidence = gate._check_evidence([_break()], "/w")
    head_a = _pr(1, "a" * 40)
    assert hollow.route("o/r", head_a, evidence, now=1, **_route_kw(store, head_a)) == "routed"
    hollow.store_path().unlink()  # the append after the edit failed
    assert (
        hollow.route("o/r", head_a, evidence, now=2, **_route_kw(store, head_a)) == "already_routed"
    )
    (row,) = hollow.records()
    assert row["recovered"] is True and row["check_ids"] == ["AC2-BREAK"]
    assert (
        hollow.route("o/r", head_a, evidence, now=3, **_route_kw(store, head_a)) == "already_routed"
    )
    assert len(hollow.records()) == 1  # recovered once, not on every ingest


def test_another_checks_later_pass_does_not_credit_the_routed_check(private_state):
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    _routed("o/r#1", a, 10, ids=("AC2-BREAK",))
    other_hollow = _break(rid="AC9-BREAK")
    other_pass = _break("PASS", rid="AC9-BREAK")
    events = [
        _executed("o/r#1", b, 20, [other_hollow]),  # a different check is hollow at b ...
        _executed("o/r#1", c, 30, [other_pass]),  # ... and passes at c; AC2 never passes
    ]
    out = hollow.report(events=events, post_merge=[], now=100)
    assert out["strengthened"] == [] and out["not_strengthened"] == ["o/r#1"]
    # Its own check hollow again on a later head and then passing does count.
    events += [_executed("o/r#1", "d" * 40, 40, [_break("PASS")])]
    assert hollow.report(events=events, post_merge=[], now=100)["strengthened"] == ["o/r#1"]


def test_unreadable_records_are_named_never_a_measured_zero(private_state, capsys):
    path = hollow.store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"kind": "routed"\n\n', encoding="utf-8")
    rows, bad = hollow.read_records()
    assert rows == [] and bad == [1]
    assert f"{path}:1" in capsys.readouterr().err
    out = hollow.report(events=[], post_merge=[], now=100)
    assert out["malformed_records"] == 1
    assert "1 routed records unreadable" in hollow.format_report(out)


# --- the value-chain row (owner decision 2026-12-19, "Count once the test is fixed") ---------------


def test_the_value_chain_row_counts_a_strengthened_hollow_test_as_its_success(
    private_state, tmp_path
):
    """acted_on: a routed finding; success: a later head or the merge passed the routed break check;
    a later head still hollow is a terminal failure; a merge the recheck could not grade is excluded,
    never a failure; no later observation is open. The row and `report` read one classifier, so the
    row's success equals the pass number's strengthened count."""
    import json
    import sqlite3

    import value_chain_monitor as monitor

    a, b = "a" * 40, "b" * 40
    since, now = 1_000, 10_000
    _routed("o/r#1", a, 2_000)  # strengthened by a later head
    _routed("o/r#2", a, 2_000)  # a later head is still hollow
    _routed("o/r#3", a, 2_000)  # merged; the recheck graded no break verdict (a timeout)
    _routed("o/r#4", a, 2_000)  # nothing graded since: open
    _routed("o/r#5", a, 2_000)  # strengthened at the merge
    _routed("o/r#6", a, 500)  # routed before the window: not this window's act
    timeout = {**_break(), "status": "ERROR", "reason": "timeout", "deliberate_break_result": {}}
    events = [
        _executed("o/r#1", b, 3_000, [_break("PASS")]),
        _executed("o/r#2", b, 3_000, [_break()]),
        _executed("o/r#4", b, 3_000, [timeout]),  # an ungradable head leaves it waiting
        _executed("o/r#6", b, 3_000, [_break("PASS")]),
    ]
    rechecks = [
        {
            "pr": "o/r#3",
            "result": "UNRUNNABLE",
            "merge_sha": "c" * 40,
            "created_ts": 4_000,
            "check_evidence": gate._check_evidence([timeout], "/w"),
        },
        {
            "pr": "o/r#5",
            "result": "PASS",
            "merge_sha": "d" * 40,
            "created_ts": 4_000,
            "check_evidence": gate._check_evidence([_break("PASS")], "/w"),
        },
    ]
    con = sqlite3.connect(tmp_path / "rows.db")
    con.execute(
        "CREATE TABLE completion_events (producer TEXT, phase TEXT, payload_json TEXT, "
        "created_ts INTEGER)"
    )
    for e in events:
        gate_row = {k: v for k, v in e.items() if k != "created_ts"}
        con.execute(
            "INSERT INTO completion_events VALUES ('runtime_ac_gate', 'verification', ?, ?)",
            (json.dumps({"runtime_ac_gate": gate_row}), e["created_ts"]),
        )
    for r in rechecks:
        row = {k: v for k, v in r.items() if k != "created_ts"}
        con.execute(
            "INSERT INTO completion_events VALUES ('runtime_ac_gate', 'post_merge_recheck', ?, ?)",
            (json.dumps({"runtime_ac_post_merge": row}), r["created_ts"]),
        )

    def row_chain():
        population = monitor._runtime_ac_population(con, since, now)
        return population["situation_chain"]

    chain = row_chain()
    assert chain["acted_on"] == 5
    assert chain["outcome"] == 3  # two strengthened, one still hollow
    assert chain["outcome_success"] == 2
    assert chain["outcome_open"] == 1 and chain["outcome_excluded"] == 1
    assert "passed the break check" in chain["success_scope"]
    # The row and the pass number agree: one classifier.
    out = hollow.report(events=events, post_merge=rechecks, now=now)
    assert out["strengthened_all"] == chain["outcome_success"] + 1  # o/r#6, before the window
    assert sorted(out["strengthened"]) == ["o/r#1", "o/r#5", "o/r#6"]
    # The chain reaches the printed row, replacing the generic edge counts.
    import capabilities

    ledger_path = tmp_path / "caps.json"
    capabilities.register("runtime-ac-checks", {"status": "canary"}, path=ledger_path)
    population = monitor._runtime_ac_population(con, since, now)
    (row,) = monitor.report(
        now=now,
        path=ledger_path,
        inputs={"edges": [], "populations": {"runtime-ac-checks": population}},
    )["rows"]
    assert (row["acted_on"], row["outcome"], row["outcome_success"]) == (5, 3, 2)
    assert "passed the break check" in "\n".join(
        monitor.format_lines({"rows": [row], "errors": []})
    )

    # DELIBERATE BREAK: without the shared rule nothing is ever strengthened, and the row's success
    # falls to 0 while acted_on still reads 5.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gate, "_confirmed_hollow_tests", lambda shadow, merged: set())
        broken = row_chain()
        assert broken["acted_on"] == 5 and broken["outcome_success"] == 0
    assert row_chain()["outcome_success"] == 2

    # No routed record on this machine is a measured zero; an unreadable one is unmeasured.
    hollow.store_path().unlink()
    assert row_chain()["acted_on"] == 0 and row_chain()["outcome_success"] == 0
    with pytest.MonkeyPatch.context() as patch:

        def unreadable(_path=None):
            raise PermissionError("denied")

        patch.setattr(hollow, "read_records", unreadable)
        assert row_chain()["acted_on"] is None and row_chain()["outcome_success"] is None


def test_a_routed_finding_is_strengthened_only_when_every_routed_check_passes(private_state):
    """The routing is the rule's only subject: an intermediate head hollow on a subset of the routed
    checks must not be confirmed by a head that passes only that subset (CodeRabbit, #1911)."""
    a, b, c, d = "a" * 40, "b" * 40, "c" * 40, "d" * 40
    routed = {"kind": "routed", "ts": 10, "target": "o/r#1", "head": a, "check_ids": ["A", "B"]}
    error = {
        **_break(rid="B"),
        "status": "ERROR",
        "reason": "timeout",
        "deliberate_break_result": {},
    }
    partial = [
        _executed("o/r#1", b, 20, [_break(rid="A"), error]),
        _executed("o/r#1", c, 30, [_break("PASS", rid="A"), error]),
    ]
    assert hollow.finding_state(routed, partial, []) != hollow.STRENGTHENED
    both = [*partial, _executed("o/r#1", d, 40, [_break("PASS", rid="A"), _break("PASS", rid="B")])]
    assert hollow.finding_state(routed, both, []) == hollow.STRENGTHENED
    # Nothing recorded after `now` counts: a replay at ts 35 has not seen head d.
    hollow._append(routed)
    assert hollow.report(events=both, post_merge=[], now=35)["strengthened_all"] == 0
    assert hollow.report(events=both, post_merge=[], now=45)["strengthened_all"] == 1


@pytest.mark.parametrize("phase", ["verification", "post_merge_recheck"])
def test_an_unreadable_gate_event_leaves_the_hollow_chain_unmeasured(
    private_state, tmp_path, phase
):
    """An unparseable verification event, or an unreadable merge recheck (it may be the only merge
    observation of a routed PR), makes every step past usable None: never the generic edges and
    never a measured `waiting`."""
    import sqlite3

    import value_chain_monitor as monitor

    con = sqlite3.connect(tmp_path / "bad.db")
    con.execute(
        "CREATE TABLE completion_events (producer TEXT, phase TEXT, payload_json TEXT, "
        "created_ts INTEGER)"
    )
    con.execute(
        "INSERT INTO completion_events VALUES ('runtime_ac_gate', ?, '{not json', 2000)", (phase,)
    )
    chain = monitor._runtime_ac_population(con, 1_000, 10_000)["situation_chain"]
    assert chain["acted_on"] is None and chain["outcome_success"] is None
    assert chain["success_scope"].startswith("unmeasured")


@pytest.mark.parametrize("behaviour", ["raises", "future_outcome"])
def test_a_route_exception_or_an_unlisted_outcome_is_still_counted(
    ingest_env, monkeypatch, behaviour
):
    """An exception is counted as `error` and named in the shadow errors (the ingest goes on); an
    outcome `route` may return in future is counted under its own name, never dropped."""
    tmp, head, _calls = ingest_env

    def route(*_a, **_k):
        if behaviour == "raises":
            raise RuntimeError("boom")
        return "future_outcome"

    monkeypatch.setattr(hollow, "route", route)
    store = Bodies()
    out = keepalive_outcomes.ingest_keepalive_outcomes(
        ["o/r"],
        _pr_fetch_fn=lambda *_: [_pr(70, head)],
        _issue_fetch_fn=lambda *_: EXECUTABLE_BODY,
        _spec_dir=tmp / "specs",
        _hollow_body_fns=(store.read, store.write),
    )
    counts = out["runtime_ac_hollow_tasks"]
    if behaviour == "raises":
        assert counts["error"] == 1
        assert any("hollow route: RuntimeError: boom" in e for e in out["runtime_ac_shadow_errors"])
    else:
        assert counts["future_outcome"] == 1
    assert sum(counts.values()) == 1


def test_shortening_a_proof_twice_changes_nothing():
    over_tail = "x" * (runtime_ac.TAIL_CHARS + 500)
    over_verdict = "v" * 60
    for count in (0, 1, 20, 21, 95):
        raw = {
            "verdict": "PASS",
            "error": over_tail,
            "green": {
                "returncode": 0,
                "stdout_tail": over_tail + "-out",
                "stderr_tail": over_tail + "-err",
            },
            "hollow_nodes": [f"tests/test_example.py::{'n' * 320}_{i}" for i in range(count)],
            "node_verdict": over_verdict,
        }
        once = runtime_ac.bounded_deliberate_break_result(raw)
        assert once is not None
        assert once["hollow_nodes_total"] == count
        assert len(once["hollow_nodes"]) == min(count, runtime_ac.MAX_HOLLOW_NODES)
        assert all(len(node) <= 300 for node in once["hollow_nodes"])
        assert len(once["error"]) == runtime_ac.TAIL_CHARS
        assert len(once["green"]["stdout_tail"]) == runtime_ac.TAIL_CHARS
        assert len(once["green"]["stderr_tail"]) == runtime_ac.TAIL_CHARS
        assert len(once["node_verdict"]) == 40
        assert runtime_ac.bounded_deliberate_break_result(once) == once


def test_a_proof_with_ninety_five_other_tests_is_read():
    import json

    payload = {
        "verdict": "PASS",
        "error": None,
        "green": {"returncode": 0, "stdout_tail": "1 passed in 0.1s", "stderr_tail": ""},
        "reason": "pass live, fail against base; 95 of 96 candidate nodes do not discriminate",
        "node_verdict": "FAIL_HOLLOW_NODES",
        "hollow_nodes": [f"tests/test_example.py::test_other_{i}" for i in range(95)],
    }
    break_row = runtime_ac._completed_result(
        {"id": "AC1-BREAK", "type": "deliberate_break", "command": BREAK_CMD},
        subprocess.CompletedProcess(
            args=["local_verify"], returncode=0, stdout=json.dumps(payload), stderr=""
        ),
        0.1,
    )
    assert break_row["status"] == "PASS"
    assert break_row["deliberate_break_result"]["hollow_nodes_total"] == 95
    assert len(break_row["deliberate_break_result"]["hollow_nodes"]) == runtime_ac.MAX_HOLLOW_NODES
    assert gate._deliberate_break_proof(break_row) == break_row["deliberate_break_result"]

    run = {
        "gate": {"verdict": "PASS"},
        "check_results": [
            {
                "id": "AC1-TEST1",
                "type": "command",
                "status": "PASS",
                "returncode": 0,
                "stdout_tail": "1 passed in 0.1s",
            },
            break_row,
        ],
    }
    assert gate.executable_checks_passed(run) is True
    assert gate.unproven_checks(run) == []


def test_a_failed_proof_with_ninety_five_names_says_hollow(private_state, monkeypatch):
    import json
    import sys

    payload = {
        "verdict": "FAIL_HOLLOW",
        "error": None,
        "green": {"returncode": 0, "stdout_tail": "95 passed in 0.4s", "stderr_tail": ""},
        "reason": "candidate tests still pass against the base implementation",
        "node_verdict": "FAIL_HOLLOW_NODES",
        "hollow_nodes": [f"tests/test_example.py::test_hollow_{i}" for i in range(95)],
    }
    break_row = runtime_ac._completed_result(
        {"id": "AC1-BREAK", "type": "deliberate_break", "command": BREAK_CMD},
        subprocess.CompletedProcess(
            args=["local_verify"], returncode=1, stdout=json.dumps(payload), stderr=""
        ),
        0.1,
    )
    run = {"gate": {"verdict": "FAIL"}, "check_results": [break_row]}
    assert gate.executable_checks_passed(run) is False

    checkout = private_state / "checkout"
    checkout.mkdir()
    spec = runtime_ac.author_issue_spec("owner/repo#1", EXECUTABLE_BODY)
    monkeypatch.setattr(runtime_ac, "run_verification", lambda *_a, **_k: run)
    monkeypatch.setattr(gate, "_worktree_interpreter", lambda *_a, **_k: sys.executable)

    result = gate.recheck_merged(spec, str(checkout))
    assert result["result"] == "UNRUNNABLE"
    assert result["reason"] == "hollow_break"


def test_a_number_that_does_not_fit_the_list_is_refused():
    cases = [
        (5, 95),
        (20, 19),
        (20, True),
        (1, True),
        (0, False),
        (5, -1),
        (5, "5"),
        (5, 5.0),
        (5, None),
        (21, 95),
    ]
    for count, bad_total in cases:
        proof = {
            "verdict": "PASS",
            "error": None,
            "green": {"returncode": 0, "stdout_tail": "1 passed in 0.1s", "stderr_tail": ""},
            "hollow_nodes": [f"tests/test_example.py::test_{i}" for i in range(count)],
            "hollow_nodes_total": bad_total,
        }
        assert runtime_ac.bounded_deliberate_break_result(proof) is None, (count, bad_total)
        row = {
            "id": "AC1-BREAK",
            "type": "deliberate_break",
            "status": "PASS",
            "deliberate_break_result": proof,
        }
        assert gate._deliberate_break_proof(row) is None, (count, bad_total)
        run = {"gate": {"verdict": "PASS"}, "check_results": [row]}
        assert gate.executable_checks_passed(run) is False, (count, bad_total)
