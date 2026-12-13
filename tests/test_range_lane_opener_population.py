"""The range lane's population comes from opener-core's range-typed records (owner, 2026-12-06).

Pinned here:
1. a fixture of opener records yields exactly the eligible range items: range-typed, state
   ``ready`` (judged startable, never started), younger than the opener's 24 h FRESH_LOCK, and
   still open and unheld on GitHub;
2. the double-dispatch rule: a target the opener started (any other state) is never selected, from
   the opener records or from the backlog, and a target with a live claim is refused by the router;
3. an unreadable or stale opener source is a NAMED block, and its counts are None, never 0;
4. blocking and drainable counts are reported side by side.
"""

from __future__ import annotations

import json
import time

import pytest

import capabilities
import claims
import feedback
import range_lane_rollout as rollout

NOW = time.time()
CAPACITY = {
    "agents": {agent: {"state": "ok"} for agent in ("claude", "codex", "gemini", "cursor", "vibe")}
}


@pytest.fixture(autouse=True)
def isolated_runtime(monkeypatch, tmp_path):
    """Never read the live opener state, claims, ledger or Brain; never spawn a preview."""
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ORCH_LOCAL_RUNTIME", str(tmp_path / "runtime"))
    monkeypatch.setenv("HANDOFF_DIR", str(tmp_path / "handoff"))
    monkeypatch.setenv("ORCH_EXPLORATION_RATE", "0")
    monkeypatch.delenv(rollout.OPENER_STATE_ENV, raising=False)
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    registry = tmp_path / "runtime" / "capabilities.json"
    original_load = capabilities.load
    monkeypatch.setattr(capabilities, "REG", registry)
    monkeypatch.setattr(
        capabilities, "load", lambda path=registry, **kwargs: original_load(path, **kwargs)
    )
    monkeypatch.setattr(rollout.router, "HANDOFF", tmp_path / "handoff")
    monkeypatch.setattr(rollout.router, "DECISION_JSON", tmp_path / "handoff" / "decision.json")
    monkeypatch.setattr(rollout.router, "BACKLOG_JSON", tmp_path / "handoff" / "backlog.json")
    monkeypatch.setattr(rollout.backlog, "BACKLOG_JSON", tmp_path / "handoff" / "backlog.json")
    monkeypatch.setattr(rollout.dispatcher, "linked_open_prs", lambda _target: [])
    monkeypatch.setattr(
        rollout,
        "_dispatch_preview",
        lambda decision: [
            {"target": a["target"], "task_type": a["task_type"], "agent": a["agent"], "mode": "x"}
            for a in decision.get("assignments") or []
        ],
    )


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _opener_state(tmp_path, records: list[dict], round_age_s: int = 300):
    root = tmp_path / "opener-core"
    (root / "targets").mkdir(parents=True)
    rounds = [
        {"round": "older", "ts": _iso(NOW - round_age_s - 900)},
        {"round": "latest", "ts": _iso(NOW - round_age_s)},
    ]
    (root / "rounds.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rounds))
    for row in records:
        name = row["target"].replace("/", "_").replace("#", "_").lower() + ".json"
        (root / "targets" / name).write_text(json.dumps(row))
    return root


RECORDS = [
    # eligible: judged startable, not started, fresh
    {"target": "o/r#1", "task_type": "testgen", "state": "ready", "at": NOW - 3600},
    # opener started it: its PR is the closer's now
    {"target": "o/r#2", "task_type": "testgen", "state": "pr_linked", "at": NOW - 86400},
    # opener retries it itself every round
    {"target": "o/r#3", "task_type": "testgen", "state": "postponed", "at": NOW - 600},
    # ready but older than FRESH_LOCK: the opener re-judges it
    {"target": "o/r#4", "task_type": "testgen", "state": "ready", "at": NOW - 3 * 86400},
    # not a range type
    {"target": "o/r#5", "task_type": "implement", "state": "ready", "at": NOW - 60},
    # outside the 30-day population window
    {"target": "o/r#6", "task_type": "testgen", "state": "pr_linked", "at": NOW - 90 * 86400},
]


def _open_issue(_target):
    return {"state": "OPEN", "labels": ["priority:normal"]}


def test_opener_records_yield_only_the_unstarted_fresh_range_item(tmp_path):
    root = _opener_state(tmp_path, RECORDS)
    payload = rollout.load_opener_payload(root, now=NOW)
    assert payload["readable"] is True and len(payload["records"]) == 6

    out = rollout.build_rollout(
        task_types={"testgen"},
        max_dispatches=1,
        backlog_payload={"items": []},
        opener_payload=payload,
        issue_state_fn=_open_issue,
        capacity_payload=CAPACITY,
        dry_run=True,
    )
    assert [i["target"] for i in out["selected_backlog"]] == ["o/r#1"], out["selected_backlog"]
    assert out["selected_backlog"][0]["source"] == "opener-core"
    assert out["eligible"] is True, out["blocked_reasons"]
    assert [a["target"] for a in out["decision"]["assignments"]] == ["o/r#1"]
    # population counts the four range records inside 30 days; three are opener-owned
    assert out["counts"]["opener_range_population"] == 4
    assert out["counts"]["opener_owned"] == 3
    assert out["counts"]["drainable"] == 1
    owned = {r["target"]: r["reason"] for r in out["skipped_backlog"]}
    assert owned["o/r#2"] == "opener-core owns it (state pr_linked)"
    assert owned["o/r#3"] == "opener-core owns it (state postponed)"
    assert "re-judges" in owned["o/r#4"]
    assert "o/r#5" not in owned and "o/r#6" not in owned
    assert "drainable=1" in rollout.format_human(out)


def test_a_backlog_item_the_opener_started_is_excluded(tmp_path):
    payload = rollout.load_opener_payload(_opener_state(tmp_path, RECORDS), now=NOW)
    out = rollout.build_rollout(
        task_types={"testgen"},
        max_dispatches=2,
        backlog_payload={
            "items": [
                {"target": "o/r#2", "task_type": "testgen", "lane": "opener"},
                {"target": "o/r#9", "task_type": "testgen", "lane": "opener"},
            ]
        },
        opener_payload=payload,
        issue_state_fn=_open_issue,
        capacity_payload=CAPACITY,
        dry_run=True,
    )
    targets = [i["target"] for i in out["selected_backlog"]]
    assert "o/r#2" not in targets, out["selected_backlog"]
    assert targets == ["o/r#9", "o/r#1"], targets
    assert {i["source"] for i in out["selected_backlog"]} == {"backlog", "opener-core"}


def test_a_target_with_a_live_claim_is_not_dispatched(tmp_path):
    payload = rollout.load_opener_payload(_opener_state(tmp_path, RECORDS[:1]), now=NOW)
    assert claims.claim("o/r#1", "opener-core-agent")
    out = rollout.build_rollout(
        task_types={"testgen"},
        max_dispatches=1,
        opener_payload=payload,
        backlog_payload={"items": []},
        issue_state_fn=_open_issue,
        capacity_payload=CAPACITY,
        dry_run=True,
    )
    assert out["decision"]["assignments"] == [], out["decision"]
    assert out["eligible"] is False
    assert any("o/r#1" in reason for reason in out["blocked_reasons"]), out["blocked_reasons"]


def test_a_missing_opener_source_is_a_named_block_not_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(
        rollout.router, "plan", lambda *a, **k: pytest.fail("an unreadable source was planned")
    )
    payload = rollout.load_opener_payload(tmp_path / "absent", now=NOW)
    assert payload["readable"] is False and payload["records"] == {}
    assert "rounds unreadable" in payload["reason"] and "controller pass" in payload["reason"]

    out = rollout.build_rollout(
        task_types={"testgen"},
        backlog_payload={"items": [{"target": "o/r#9", "task_type": "testgen", "lane": "opener"}]},
        opener_payload=payload,
        capacity_payload=CAPACITY,
        dry_run=True,
    )
    assert out["eligible"] is False and out["counts"]["selected"] == 0
    assert out["counts"]["opener_range_population"] is None
    assert out["counts"]["drainable"] is None
    assert out["blocked_details"][0]["reason"] == "opener_source_unreadable"
    assert "rounds unreadable" in out["blocked_reasons"][0]


def test_the_discovered_path_reads_the_opener_state_dir(tmp_path, monkeypatch):
    """No explicit inputs (the tick's call): the opener dir under ORCH_STATE_DIR is read."""
    _opener_state(tmp_path / "state", RECORDS[:2])
    monkeypatch.setattr(rollout, "_load_backlog_payload", lambda **_k: {"items": []})
    monkeypatch.setattr(rollout, "_gh_issue_state", _open_issue)
    out = rollout.build_rollout(task_types={"testgen"}, max_dispatches=1, capacity_payload=CAPACITY)
    assert out["opener_source"]["readable"] is True
    assert out["opener_source"]["source"].endswith("state/opener-core")
    assert [i["target"] for i in out["selected_backlog"]] == ["o/r#1"]


def test_a_stale_opener_round_blocks_with_its_age(tmp_path):
    root = _opener_state(tmp_path, RECORDS, round_age_s=rollout.OPENER_ROUND_MAX_AGE_S + 60)
    payload = rollout.load_opener_payload(root, now=NOW)
    assert payload["readable"] is False and payload["detail"] == "opener_source_stale"
    out = rollout.build_rollout(
        task_types={"testgen"},
        backlog_payload={"items": []},
        opener_payload=payload,
        capacity_payload=CAPACITY,
        dry_run=True,
    )
    assert out["blocked_details"][0]["reason"] == "opener_source_stale"
    assert out["blocked_details"][0]["round_age_s"] > rollout.OPENER_ROUND_MAX_AGE_S
    assert "min old" in out["blocked_reasons"][0]


def test_unparseable_records_are_counted_not_dropped_silently(tmp_path):
    root = _opener_state(tmp_path, RECORDS[:1])
    (root / "targets" / "torn.json").write_text("{not json")
    payload = rollout.load_opener_payload(root, now=NOW)
    assert payload["readable"] is True and payload["unreadable_records"] == 1


@pytest.mark.parametrize(
    "issue_state_fn, defer, expected",
    [
        (lambda _t: {"state": "CLOSED", "labels": []}, None, "issue is CLOSED"),
        (lambda _t: {"state": "OPEN", "labels": ["agents:paused"]}, None, "held: agents:paused"),
        (lambda _t: (_ for _ in ()).throw(RuntimeError("gh down")), None, "issue state unreadable"),
        (_open_issue, "rate-limited", "issue state unchecked: gh deferred (rate-limited)"),
    ],
)
def test_a_candidate_whose_issue_cannot_be_confirmed_is_dropped_with_a_reason(
    tmp_path, issue_state_fn, defer, expected
):
    payload = rollout.load_opener_payload(_opener_state(tmp_path, RECORDS[:1]), now=NOW)
    out = rollout.build_rollout(
        task_types={"testgen"},
        backlog_payload={"items": []},
        opener_payload=payload,
        issue_state_fn=issue_state_fn,
        capacity_payload=CAPACITY,
        dry_run=True,
        gh_defer_reason=defer,
    )
    assert out["counts"]["selected"] == 0 and out["counts"]["drainable"] == 0
    reasons = {r["target"]: r["reason"] for r in out["skipped_backlog"]}
    assert reasons["o/r#1"].startswith(expected), reasons
    dropped = next(d for d in out["blocked_details"] if d["reason"] == "opener_candidates_dropped")
    assert dropped["count"] == 1 and dropped["targets"] == ["o/r#1"]
    assert "drainable 0" in out["blocked_reasons"][-1]


def test_linked_pr_opened_after_ready_and_claim_released_blocks_candidate_and_launch(
    tmp_path, monkeypatch, capsys
):
    """Regression (#1599): a linked PR opened after opener-core wrote `ready` (and after the
    PR author released their local claim) must fail closed before launch through dispatcher.run."""
    _opener_state(tmp_path / "state", RECORDS[:1])
    payload = rollout.load_opener_payload(tmp_path / "state" / "opener-core", now=NOW)
    # Simulate the PR author claiming, opening PR #42, and releasing their claim before opener-core
    # reconciles the `ready` record to `pr_linked`.
    assert claims.claim("o/r#1", "pr-author")
    assert claims.release("o/r#1", "pr-author")
    assert claims.holder("o/r#1") is None

    monkeypatch.setattr(rollout.dispatcher, "linked_open_prs", lambda target: [42])
    out = rollout.build_rollout(
        task_types={"testgen"},
        max_dispatches=1,
        backlog_payload={"items": []},
        opener_payload=payload,
        issue_state_fn=_open_issue,
        capacity_payload=CAPACITY,
        dry_run=False,
    )
    assert out["selected_backlog"] == [], out["selected_backlog"]
    assert out["decision"]["assignments"] == [], out["decision"]
    assert out["eligible"] is False
    assert out["counts"]["drainable"] == 0
    assert claims.holder("o/r#1") is None
    reasons = {r["target"]: r["reason"] for r in out["skipped_backlog"]}
    assert "#42" in reasons["o/r#1"], reasons

    # Also verify the enabled --apply CLI path cannot launch through dispatcher.run.
    launched = []
    monkeypatch.setenv(rollout.ENV_FLAG, "1")
    monkeypatch.setattr(
        rollout, "_load_backlog_payload", lambda **_k: {"source": "live", "items": []}
    )
    monkeypatch.setattr(rollout, "_gh_issue_state", _open_issue)
    monkeypatch.setattr(rollout.capacity, "build", lambda: CAPACITY)
    monkeypatch.setattr(
        rollout.dispatcher,
        "run",
        lambda decision, **kwargs: launched.append((decision, kwargs))
        or {"launched": [{"target": a["target"]} for a in decision.get("assignments") or []]},
    )
    rc = rollout.main(["--apply", "--confirm-rollout", "--json", "--max-dispatches", "1"])
    assert rc == 0
    result = json.loads(capsys.readouterr().out)
    assert launched == [], f"dispatcher.run was called despite linked PR #42: {launched}"
    assert result["eligible"] is False
    assert result["dispatch_result"] == {"count": 0, "blocked": True}
    assert result["counts"]["dispatched"] == 0


@pytest.mark.parametrize(
    "linked_prs_fn, expected_fragment",
    [
        (lambda _t: None, "linked PR state unreadable"),
        (lambda _t: (_ for _ in ()).throw(RuntimeError("gh down")), "linked PR state unreadable"),
        (lambda _t: "not-a-list", "linked PR state unreadable"),
        (lambda _t: [True], "linked PR state unreadable"),
        (lambda _t: [0], "linked PR state unreadable"),
        (lambda _t: [734, 736], "linked open PR owns it (#734, #736)"),
    ],
)
def test_linked_pr_check_fails_closed_for_opener_candidates(
    tmp_path, linked_prs_fn, expected_fragment
):
    payload = rollout.load_opener_payload(_opener_state(tmp_path, RECORDS[:1]), now=NOW)
    out = rollout.build_rollout(
        task_types={"testgen"},
        backlog_payload={"items": []},
        opener_payload=payload,
        issue_state_fn=_open_issue,
        linked_prs_fn=linked_prs_fn,
        capacity_payload=CAPACITY,
        dry_run=True,
    )
    assert out["counts"]["selected"] == 0 and out["counts"]["drainable"] == 0
    assert out["eligible"] is False
    reasons = {r["target"]: r["reason"] for r in out["skipped_backlog"]}
    assert expected_fragment in reasons["o/r#1"], reasons


@pytest.mark.parametrize(
    "linked_fn, extra_args, expected_fragment",
    [
        (lambda _t: [42], [], "linked open PR owns it (#42)"),
        (lambda _t: None, [], "linked PR state unreadable"),
        (
            lambda _t: (_ for _ in ()).throw(RuntimeError("gh down")),
            [],
            "linked PR state unreadable",
        ),
        (
            lambda _t: pytest.fail("deferred launch must not query GitHub"),
            ["--gh-defer-reason", "rate-limited"],
            "linked PR state unchecked: gh deferred (rate-limited)",
        ),
    ],
)
def test_prelaunch_guard_blocks_dispatcher_run_and_releases_claim(
    tmp_path, monkeypatch, capsys, linked_fn, extra_args, expected_fragment
):
    """Even if a linked PR opens (or becomes unreadable) after build_rollout planned and claimed,
    main --apply must block launch through dispatcher.run and release the acquired claim."""
    assert claims.claim("o/r#1", "codex")
    decision_path = tmp_path / "handoff" / "decision.json"
    monkeypatch.setenv(rollout.ENV_FLAG, "1")
    monkeypatch.setattr(
        rollout,
        "build_rollout",
        lambda **_k: {
            "eligible": True,
            "decision": {
                "assignments": [
                    {
                        "target": "o/r#1",
                        "task_type": "testgen",
                        "lane": "opener",
                        "agent": "codex",
                    }
                ]
            },
            "counts": {"selected": 1, "assigned": 1, "dispatched": 0},
            "dispatch_preview": [
                {"target": "o/r#1", "task_type": "testgen", "agent": "codex", "mode": "x"}
            ],
            "blocked_reasons": [],
            "blocked_details": [],
            "rejected_assignments": [],
            "evidence_acquisition": {
                "status": "routed",
                "routed": ["o/r#1"],
                "selected": ["o/r#1"],
                "assigned": ["o/r#1"],
                "not_assigned": [],
                "dispatched": [],
            },
            "read_only": False,
            "max_dispatches": 1,
            "task_types": ["testgen"],
        },
    )
    monkeypatch.setattr(rollout.dispatcher, "linked_open_prs", linked_fn)
    monkeypatch.setattr(
        rollout.dispatcher,
        "run",
        lambda *a, **k: pytest.fail("dispatcher.run called despite linked-PR launch guard"),
    )
    beats = []
    monkeypatch.setattr(
        rollout.capabilities, "production_heartbeat", lambda *a, **k: beats.append((a, k))
    )

    rc = rollout.main(["--apply", "--confirm-rollout", "--json", *extra_args])
    assert rc == 0
    result = json.loads(capsys.readouterr().out)
    assert result["eligible"] is False
    assert result["counts"]["assigned"] == 0
    assert result["counts"]["dispatched"] == 0
    assert result["dispatch_preview"] == []
    assert result["dispatch_result"] == {"count": 0, "blocked": True}
    assert any(expected_fragment in r for r in result["blocked_reasons"]), result["blocked_reasons"]
    assert result["evidence_acquisition"]["assigned"] == []
    assert len(result["evidence_acquisition"]["not_assigned"]) == 1
    assert result["evidence_acquisition"]["not_assigned"][0]["target"] == "o/r#1"
    assert expected_fragment in result["evidence_acquisition"]["not_assigned"][0]["reason"]
    human = rollout.format_human(result)
    assert "assignments=0 dispatched=0" in human
    assert "routed 1 assigned 0 dispatched 0" in human
    assert "dispatch preview:" not in human
    assert claims.holder("o/r#1") is None
    assert not decision_path.exists()
    assert beats == []


def test_prelaunch_guard_mixed_results_launches_only_allowed_and_updates_reports(
    tmp_path, monkeypatch, capsys
):
    """When one claimed target passes the linked-PR launch guard and another is blocked,
    only the allowed target reaches DECISION_JSON and dispatcher.run, only the rejected claim
    is released, and dispatch_preview / evidence_acquisition reflect the retained set."""
    assert claims.claim("o/r#1", "codex")
    assert claims.claim("o/r#2", "claude")
    decision_path = tmp_path / "handoff" / "decision.json"
    monkeypatch.setenv(rollout.ENV_FLAG, "1")
    monkeypatch.setattr(
        rollout,
        "build_rollout",
        lambda **_k: {
            "eligible": True,
            "read_only": False,
            "max_dispatches": 2,
            "task_types": ["testgen"],
            "decision": {
                "assignments": [
                    {
                        "target": "o/r#1",
                        "task_type": "testgen",
                        "lane": "opener",
                        "agent": "codex",
                    },
                    {
                        "target": "o/r#2",
                        "task_type": "testgen",
                        "lane": "opener",
                        "agent": "claude",
                    },
                ]
            },
            "dispatch_preview": [
                {"target": "o/r#1", "task_type": "testgen", "agent": "codex", "mode": "x"},
                {"target": "o/r#2", "task_type": "testgen", "agent": "claude", "mode": "x"},
            ],
            "counts": {"selected": 2, "assigned": 2, "dispatched": 0},
            "blocked_reasons": [],
            "blocked_details": [],
            "rejected_assignments": [],
            "evidence_acquisition": {
                "status": "routed",
                "routed": ["o/r#0", "o/r#1", "o/r#2"],
                "selected": ["o/r#1", "o/r#2"],
                "assigned": ["o/r#1", "o/r#2"],
                "not_assigned": [{"target": "o/r#0", "reason": "not in the backlog this run read"}],
                "dispatched": [],
            },
        },
    )
    monkeypatch.setattr(
        rollout.dispatcher,
        "linked_open_prs",
        lambda target: [42] if target == "o/r#2" else [],
    )
    launched = []
    monkeypatch.setattr(
        rollout.dispatcher,
        "run",
        lambda decision, **kwargs: launched.append((decision, kwargs))
        or {"launched": [{"target": a["target"]} for a in decision.get("assignments") or []]},
    )
    monkeypatch.setattr(rollout.capabilities, "production_heartbeat", lambda *a, **k: None)

    rc = rollout.main(["--apply", "--confirm-rollout", "--json"])
    assert rc == 0
    result = json.loads(capsys.readouterr().out)

    assert len(launched) == 1
    dispatched_decision, kwargs = launched[0]
    assert kwargs == {"dry_run": False}
    assert [a["target"] for a in dispatched_decision["assignments"]] == ["o/r#1"]

    written_decision = json.loads(decision_path.read_text(encoding="utf-8"))
    assert [a["target"] for a in written_decision["assignments"]] == ["o/r#1"]

    assert (claims.holder("o/r#1") or {}).get("agent") == "codex"
    assert claims.holder("o/r#2") is None

    assert result["eligible"] is True
    assert result["counts"]["assigned"] == 1
    assert result["counts"]["dispatched"] == 1
    assert [row["target"] for row in result["dispatch_preview"]] == ["o/r#1"]
    assert result["evidence_acquisition"]["assigned"] == ["o/r#1"]
    assert result["evidence_acquisition"]["dispatched"] == ["o/r#1"]
    assert result["evidence_acquisition"]["not_assigned"] == [
        {"target": "o/r#0", "reason": "not in the backlog this run read"},
        {"target": "o/r#2", "reason": "linked open PR owns it (#42)"},
    ]
    human = rollout.format_human(result)
    assert "assignments=1 dispatched=1" in human
    assert "routed 3 assigned 1 dispatched 1" in human
    assert "dispatch preview:\n  o/r#1:" in human
    assert "  o/r#2:" not in human


def test_backlog_item_shadowing_ready_record_with_linked_pr_is_dropped(tmp_path):
    """A backlog item that also has a `ready` opener record must not bypass the linked-PR guard."""
    payload = rollout.load_opener_payload(_opener_state(tmp_path, RECORDS[:1]), now=NOW)
    out = rollout.build_rollout(
        task_types={"testgen"},
        max_dispatches=2,
        backlog_payload={"items": [{"target": "o/r#1", "task_type": "testgen", "lane": "opener"}]},
        opener_payload=payload,
        issue_state_fn=_open_issue,
        linked_prs_fn=lambda target: [42] if target == "o/r#1" else [],
        capacity_payload=CAPACITY,
        dry_run=True,
    )
    assert out["selected_backlog"] == [], out["selected_backlog"]
    assert out["counts"]["drainable"] == 0
    assert out["eligible"] is False
    reasons = [r["reason"] for r in out["skipped_backlog"] if r["target"] == "o/r#1"]
    assert reasons == ["linked open PR owns it (#42)"], reasons


def test_a_history_read_keeps_the_records_of_a_stale_opener_the_dispatch_read_refuses(tmp_path):
    """2026-12-13: the value-chain monitor counts the lane's situations from these records. A stale
    last round makes them an unsafe basis for DISPATCH (the double-dispatch rule), not an unreadable
    record of the past, so `require_fresh=False` reads them; a missing state dir is still unread."""
    root = _opener_state(tmp_path, RECORDS, round_age_s=rollout.OPENER_ROUND_MAX_AGE_S + 600)
    assert rollout.load_opener_payload(root, now=NOW)["readable"] is False
    history = rollout.load_opener_payload(root, now=NOW, require_fresh=False)
    assert history["readable"] is True and len(history["records"]) == 6
    assert (
        rollout.load_opener_payload(tmp_path / "absent", now=NOW, require_fresh=False)["readable"]
        is False
    )
    # The monitor's 90-day window takes o/r#6 too; the lane's own scan keeps its 30 days.
    since90 = NOW - 90 * 86400 - 60
    assert rollout.opener_range_targets(history, since90, NOW) == [
        "o/r#1",
        "o/r#2",
        "o/r#3",
        "o/r#4",
        "o/r#6",
    ]
    assert rollout._opener_population(history, {"testgen"}, NOW)[2] == 4
