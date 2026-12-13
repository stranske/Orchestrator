"""The range slot runs on its situation, not on the clock (2026-12-13).

range-lane-rollout's daily slot went 143 days without an invocation. Its handoff situation is a
range-typed opener record judged startable and left unstarted because the opener's cap was full
(`ready-wait-slot`): such waits lasted 77-944 min (median ~200) over the 39.6 days to 2026-12-13,
and the opener starts every other range-typed issue in the round that judges it. A once-a-day run
met that situation only by chance. The tick now asks `slot_due` on every pass.

Pinned here:
1. a fresh range-typed ready record with no recent slot dispatch is due; the reading names both
   numbers (ready N, last dispatch);
2. the slot's own dispatch stamp holds the next one for SLOT_DISPATCH_INTERVAL_S and then clears,
   on the ONE constant both sides read (latched-gate check, question 3);
3. the drained state prints `ready 0 ... not due` (question 4), and an unreadable opener source
   prints `ready unread`, never 0;
4. a row the opener holds one round for triage is a start in progress, never a candidate;
5. a dispatching apply writes the stamp; `--due` exits 0 when due and 1 when not;
6. the tick consults `--due` and can run the rollout on it.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time

import pytest
from test_cadence_period import _definition

import paths
import range_lane_rollout as rollout

NOW = 1_797_200_000.0


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv(rollout.OPENER_STATE_ENV, raising=False)


def _payload(*rows: dict) -> dict:
    return {
        "source": "fixture",
        "readable": True,
        "round_age_s": 60,
        "records": {row["target"]: row for row in rows},
    }


def _ready(target: str = "o/r#1", task_type: str = "testgen", age_s: float = 600, **extra):
    return {"target": target, "task_type": task_type, "state": "ready", "at": NOW - age_s, **extra}


def test_a_fresh_ready_range_record_with_no_recent_dispatch_is_due(tmp_path):
    due = rollout.slot_due(
        NOW, opener_payload=_payload(_ready()), stamp_path=tmp_path / "never-written.json"
    )
    assert due["due"] is True
    assert due["ready"] == 1 and due["targets"] == ["o/r#1"]
    line = rollout.format_slot_due(due)
    assert "ready 1" in line and "last dispatch never" in line and ": due (" in line


def test_the_dispatch_stamp_holds_the_slot_for_one_interval_then_clears(tmp_path):
    stamp = tmp_path / "stamp.json"
    rollout.record_slot_dispatch(["o/r#9"], now=NOW - 3600, path=stamp)
    held = rollout.slot_due(NOW, opener_payload=_payload(_ready()), stamp_path=stamp)
    assert held["due"] is False and held["ready"] == 1
    assert held["last_dispatch_age_s"] == 3600
    assert "dispatched 1 h ago" in held["reason"]

    later = NOW - 3600 + rollout.SLOT_DISPATCH_INTERVAL_S
    cleared = rollout.slot_due(later, opener_payload=_payload(_ready()), stamp_path=stamp)
    assert cleared["due"] is True


def test_the_drained_state_prints_zero_and_an_unread_source_never_does(tmp_path):
    started = {**_ready(), "state": "pr_linked"}
    implement = _ready("o/r#2", task_type="implement")
    stale = _ready("o/r#3", age_s=rollout.OPENER_READY_MAX_AGE_S + 60)
    drained = rollout.slot_due(
        NOW, opener_payload=_payload(started, implement, stale), stamp_path=tmp_path / "s.json"
    )
    assert drained["due"] is False and drained["ready"] == 0
    assert "ready 0, last dispatch never: not due" in rollout.format_slot_due(drained)

    unread = rollout.slot_due(
        NOW,
        opener_payload={"readable": False, "reason": "opener-core state /x is absent"},
        stamp_path=tmp_path / "s.json",
    )
    assert unread["due"] is False and unread["ready"] is None
    assert "ready unread" in rollout.format_slot_due(unread)
    assert "/x is absent" in unread["reason"]


def test_a_row_held_one_round_for_triage_is_never_a_candidate(tmp_path):
    held = _ready(triage_wait={"at": NOW - 60, "round": "r", "agent": "codex"})
    due = rollout.slot_due(NOW, opener_payload=_payload(held), stamp_path=tmp_path / "s.json")
    assert due["ready"] == 0 and due["due"] is False
    candidates, owned, population = rollout._opener_population(
        _payload(held), set(rollout.RANGE_TASK_TYPES), NOW
    )
    assert candidates == [] and population == 1
    assert owned[0]["reason"].startswith("opener-core holds it one round for triage")


def test_a_dispatching_apply_writes_the_stamp_the_due_check_reads(monkeypatch, tmp_path, capsys):
    handoff = tmp_path / "handoff"
    monkeypatch.setenv(rollout.ENV_FLAG, "1")
    monkeypatch.setattr(rollout.router, "HANDOFF", handoff)
    monkeypatch.setattr(rollout.router, "DECISION_JSON", handoff / "decision.json")
    monkeypatch.setattr(
        rollout,
        "build_rollout",
        lambda **_kwargs: {
            "eligible": True,
            "decision": {"assignments": [{"target": "o/r#1", "capability_ids": []}]},
            "counts": {"selected": 1, "assigned": 1, "dispatched": 0},
        },
    )
    monkeypatch.setattr(rollout.capabilities, "production_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(rollout.dispatcher, "linked_open_prs", lambda _target: [])
    monkeypatch.setattr(
        rollout.dispatcher,
        "run",
        lambda decision, **kwargs: {
            "launched": [{"target": a["target"]} for a in decision["assignments"]]
        },
    )
    assert not rollout.last_dispatch_path().exists()
    before = time.time()
    assert rollout.main(["--apply", "--confirm-rollout", "--json"]) == 0
    capsys.readouterr()
    written = json.loads(rollout.last_dispatch_path().read_text())
    assert written["targets"] == ["o/r#1"] and written["ts"] >= int(before)
    assert rollout._last_dispatch_ts() == written["ts"]


def test_due_cli_exits_zero_when_due_and_one_when_not(monkeypatch, capsys):
    monkeypatch.setattr(rollout, "load_opener_payload", lambda **_kw: _payload(_ready(age_s=0)))
    monkeypatch.setattr(rollout.time, "time", lambda: NOW)
    assert rollout.main(["--due"]) == 0
    assert capsys.readouterr().out.startswith("range slot: ready 1")
    rollout.record_slot_dispatch(["o/r#1"], now=NOW)
    assert rollout.main(["--due", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["due"] is False


@pytest.mark.parametrize(
    ("blocker", "daily", "readiness", "apply_count"),
    [
        ("recent dispatch", True, "ready 1, last dispatch 0 h ago: not due", 0),
        ("recent dispatch", False, "ready 1, last dispatch 0 h ago: not due", 0),
        ("disabled", False, "[disabled] range-rollout skipped", 0),
        ("retired", False, "[retired] range-rollout skipped", 0),
        ("gh deferred", False, "live dispatch, gh deferred", 0),
        ("retry backoff", False, "range slot: ready 1, last dispatch never: due", 0),
        (None, False, "range slot: ready 1, last dispatch never: due", 1),
        (None, True, "range slot: ready 1, last dispatch never: due", 1),
    ],
)
def test_tick_runs_guarded_situation_apply_only_when_allowed(
    tmp_path, blocker, daily, readiness, apply_count
):
    state = rollout.last_dispatch_path().parent
    opener = state / "opener-core"
    (opener / "targets").mkdir(parents=True)
    (opener / "rounds.jsonl").write_text(
        json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n"
    )
    (opener / "targets" / "target.json").write_text(json.dumps({**_ready(), "at": time.time()}))
    if not daily:
        (state / ".last-range-rollout").touch()
    if blocker == "recent dispatch":
        rollout.record_slot_dispatch(["o/r#9"])
    if blocker == "retry backoff":
        (state / ".fail-range-rollout").touch()

    calls = tmp_path / "calls"
    source = (paths.REPO_ROOT / "orchestrate.sh").read_text()
    tick = (
        source.split("# The slot runs on its SITUATION", 1)[1]
        .split("if _cadence_due runtime-ac-flow", 1)[0]
        .partition("\n")[2]
    )
    script = "\n".join(
        [
            "set -e",
            "mode=active",
            f"STAMP_DIR={shlex.quote(str(state))}",
            f"ORCH={shlex.quote(str(paths.MODULE_DIR))}",
            "ORCH_RANGE_LANE_ROLLOUT=1",
            f"ORCH_DISABLE_STEPS={'range-rollout' if blocker == 'disabled' else ''}",
            "cadence_known() { return 0; }",
            "cadence_stamp() { echo .last-range-rollout; }",
            "cadence_days() { echo 0; }",
            "cadence_retired() { "
            + ("echo retired;" if blocker == "retired" else "return 1;")
            + " }",
            f"_gh_deferred() {{ return {0 if blocker == 'gh deferred' else 1}; }}",
            *(
                _definition(name)
                for name in (
                    "_step_disabled",
                    "_step_retired",
                    "_due",
                    "_cadence_due",
                    "_attempt_ok",
                    "_mark_ok",
                    "_mark_success",
                    "_mark_fail",
                )
            ),
            # Execute the real local probes, and capture the call at the apply boundary.
            'python3() { if [[ "$*" == *--json* ]]; then'
            f' printf "%s\n" "$*" >> {shlex.quote(str(calls))};'
            f' else {shlex.quote(sys.executable)} "$@"; fi; }}',
            tick,
        ]
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    assert readiness in result.stdout, result.stdout
    invocations = calls.read_text().splitlines() if calls.exists() else []
    assert len(invocations) == apply_count, invocations
    if invocations:
        assert "--opener-only" in invocations[0]
        assert "--apply --confirm-rollout" in invocations[0]
        assert "--cached-backlog" not in invocations[0]


@pytest.fixture
def planned(monkeypatch):
    calls = []
    monkeypatch.setattr(rollout, "_capacity_snapshot", lambda _payload: {})
    monkeypatch.setattr(rollout.router, "learned_ranks", lambda: {})
    monkeypatch.setattr(
        rollout.router,
        "plan",
        lambda rows, *_args, **_kw: calls.append(rows) or {"assignments": []},
    )
    monkeypatch.setattr(rollout.time, "time", lambda: NOW)
    return calls


def test_cached_backlog_triage_duplicate_does_not_spend_the_cap(monkeypatch, planned):
    held = _ready(triage_wait={"at": NOW - 60})
    next_row = _ready("o/r#2")
    monkeypatch.setattr(rollout, "load_opener_payload", lambda **_kw: _payload(held))
    monkeypatch.setattr(
        rollout,
        "_load_backlog_payload",
        lambda **_kw: {
            "source": "cached",
            "items": [{**r, "lane": "opener"} for r in (held, next_row)],
        },
    )
    rollout.build_rollout(cached_backlog=True, max_dispatches=1, linked_prs_fn=lambda _: [])
    assert [[row["target"] for row in rows] for rows in planned] == [["o/r#2"]]


def test_situation_plans_only_fresh_open_unheld_opener_rows_without_linked_prs(
    monkeypatch, planned
):
    opener_reads = []
    checks = []

    def read_opener(**_kwargs):
        opener_reads.append(True)
        return _payload(
            _ready("o/r#1"),
            _ready("o/r#2"),
            _ready("o/r#3"),
            _ready("o/r#4", age_s=rollout.OPENER_READY_MAX_AGE_S + 1),
            _ready("o/r#5"),
        )

    def issue(target):
        checks.append(target)
        return {
            "state": "CLOSED" if target == "o/r#1" else "OPEN",
            "labels": ["intake:held"] if target == "o/r#2" else [],
        }

    monkeypatch.setattr(rollout, "load_opener_payload", read_opener)
    monkeypatch.setattr(
        rollout,
        "_load_backlog_payload",
        lambda **_kw: {"items": [{**_ready("o/r#99"), "lane": "opener"}]},
    )
    rollout.build_rollout(
        opener_only=True,
        max_dispatches=1,
        dry_run=False,
        issue_state_fn=issue,
        linked_prs_fn=lambda target: [9] if target == "o/r#3" else [],
    )
    assert opener_reads == [True]
    assert set(checks) == {"o/r#1", "o/r#2", "o/r#3", "o/r#5"}
    assert [[row["target"] for row in rows] for rows in planned] == [["o/r#5"]]
