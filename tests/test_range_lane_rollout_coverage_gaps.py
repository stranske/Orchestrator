"""Hermetic branch coverage for the guarded range-lane rollout planner."""

from __future__ import annotations

import json

import pytest

import capabilities
import feedback
import range_lane_rollout as rollout
import router


@pytest.fixture(autouse=True)
def isolated_runtime(monkeypatch, tmp_path):
    """A planner test must never discover or dispatch from the live runtime."""
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("ORCH_LOCAL_RUNTIME", str(runtime))
    monkeypatch.setenv("HANDOFF_DIR", str(tmp_path / "handoff"))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    # load() captured REG as a default at import time: pass the isolated path explicitly.
    original_load = capabilities.load
    original_lock = capabilities._locked

    def isolated_lock(path, **kwargs):
        assert path == registry, f"live capability path reached: {path}"
        return original_lock(path, **kwargs)

    monkeypatch.setattr(capabilities, "_locked", isolated_lock)
    registry = runtime / "capabilities.json"
    monkeypatch.setattr(capabilities, "REG", registry)
    monkeypatch.setattr(
        capabilities, "load", lambda path=registry, **kwargs: original_load(path, **kwargs)
    )
    monkeypatch.setattr(rollout.router, "HANDOFF", tmp_path / "handoff")
    monkeypatch.setattr(rollout.router, "DECISION_JSON", tmp_path / "handoff" / "decision.json")
    monkeypatch.setattr(rollout.router, "BACKLOG_JSON", tmp_path / "handoff" / "backlog.json")
    monkeypatch.setattr(rollout.backlog, "BACKLOG_JSON", tmp_path / "handoff" / "backlog.json")


def test_cached_backlog_distinguishes_valid_invalid_and_missing_payloads(tmp_path):
    cache = tmp_path / "backlog.json"
    cache.write_text(json.dumps({"items": [{"target": "o/r#1"}]}), encoding="utf-8")
    assert rollout._cached_backlog_payload(cache) == {
        "items": [{"target": "o/r#1"}],
        "source": "cached",
    }

    cache.write_text("[]", encoding="utf-8")
    assert rollout._cached_backlog_payload(cache) == {"source": "cached-invalid", "items": []}

    cache.unlink()
    assert rollout._cached_backlog_payload(cache) == {"source": "cached-missing", "items": []}


def test_filter_backlog_keeps_only_limited_eligible_opener_tasks():
    selected, skipped = rollout._filter_backlog(
        {
            "items": [
                {"target": "o/r#1", "task_type": "testgen", "lane": "opener", "labels": ["x"]},
                {"target": "o/r#2", "task_type": "testgen", "lane": "closer"},
                {"target": "o/r#3", "task_type": "implement", "lane": "opener"},
                {"task_type": "testgen", "lane": "opener"},
                {"target": "o/r#4", "task_type": "testgen", "lane": "opener"},
                {"target": "o/r#5", "task_type": "testgen", "lane": "opener"},
            ]
        },
        task_types={"testgen"},
        max_items=2,
    )
    # o/r#5 is eligible too: only the max_items cap keeps it out.
    assert [item["target"] for item in selected] == ["o/r#1", "o/r#4"]
    assert selected[0]["labels"] == ["x"]
    assert [item["reason"] for item in skipped] == [
        "not opener lane",
        "not a range-lane task type",
        "missing target",
    ]


def test_sanitize_decision_rejects_each_unsafe_assignment_kind(monkeypatch):
    monkeypatch.setattr(router, "BACKUP_AGENTS", {"spare"})  # no real backup seat since 2026-11-11
    decision, rejected = rollout._sanitize_decision(
        {
            "assignments": [
                {"target": "o/r#1", "task_type": "testgen", "lane": "closer", "agent": "codex"},
                {"target": "o/r#2", "task_type": "implement", "lane": "opener", "agent": "codex"},
                {"target": "o/r#3", "task_type": "testgen", "lane": "opener", "agent": "spare"},
                {"target": "o/r#4", "task_type": "testgen", "lane": "opener", "agent": "codex"},
                {"target": "o/r#5", "task_type": "testgen", "lane": "opener", "agent": "codex"},
            ],
            "notes": ["router result"],
        },
        {"testgen"},
        {"o/r#4"},
    )
    assert [item["target"] for item in decision["assignments"]] == ["o/r#4"]
    assert [row["reason"] for row in rejected] == [
        "not opener lane",
        "not a selected range-lane task type",
        "backup/paygo agent is not allowed in automatic range-lane rollout",
        "assignment escaped the explicit campaign targets",
    ]
    assert decision["notes"] == ["router result", "rejected 4 unsafe range-lane assignments"]


def test_build_rollout_reports_zero_cap_and_router_rejections_without_dispatch(monkeypatch):
    payload = {"items": [{"target": "o/r#1", "task_type": "testgen", "lane": "opener"}]}
    previewed = []
    monkeypatch.setattr(
        rollout, "_dispatch_preview", lambda decision: previewed.append(decision) or []
    )

    zero = rollout.build_rollout(
        backlog_payload=payload, capacity_payload={}, max_dispatches=0, dry_run=True
    )
    assert zero["eligible"] is False
    assert zero["blocked_details"] == [{"reason": "max_dispatch_cap_zero", "max_dispatches": 0}]
    assert not previewed

    monkeypatch.setattr(
        rollout.router,
        "plan",
        lambda *_args, **_kwargs: {
            "assignments": [],
            "rejections": [{"target": "o/r#1", "reason": "held", "claimed_by": "other"}],
        },
    )
    rejected = rollout.build_rollout(
        backlog_payload=payload, capacity_payload={}, max_dispatches=1, dry_run=True
    )
    assert rejected["eligible"] is False
    assert rejected["blocked_reasons"] == ["o/r#1: held by other"]
    assert rejected["blocked_details"] == [
        {"target": "o/r#1", "reason": "held", "claimed_by": "other"}
    ]


def test_build_rollout_reports_router_zero_assignment_and_formats_campaign(monkeypatch):
    monkeypatch.setattr(rollout.router, "plan", lambda *_args, **_kwargs: {"assignments": []})
    report = rollout.build_rollout(
        backlog_payload={"items": [{"target": "o/r#1", "task_type": "testgen", "lane": "opener"}]},
        capacity_payload={},
        max_dispatches=1,
    )
    assert report["blocked_details"] == [{"reason": "router_zero_assignments", "notes": []}]
    report["campaign"] = {"repos": {"o/r": {"merged": True}, "o/s": {"merged": False}}}
    assert "campaign: repos 2, dispatched 0, merged 1" in rollout.format_human(report)


def test_main_refuses_unguarded_active_request(capsys):
    assert rollout.main(["--apply"]) == 2
    assert "requires" in capsys.readouterr().out


def test_main_rejects_record_campaign_without_a_campaign_file():
    with pytest.raises(SystemExit) as exc:
        rollout.main(["--record-campaign"])
    assert exc.value.code == 2


def test_offline_selftest_exercises_guarded_planner_without_a_dispatch(monkeypatch, tmp_path):
    """The module selftest is useful coverage only when its preview cannot launch anything."""
    # HANDOFF unset → pop restore; exploration rate pre-set → assign restore (both CI gaps).
    monkeypatch.delenv("HANDOFF_DIR", raising=False)
    monkeypatch.setenv("ORCH_EXPLORATION_RATE", "0.25")
    monkeypatch.setattr(
        rollout.dispatcher,
        "run",
        lambda decision, **kwargs: {
            "launched": [
                {
                    "target": item["target"],
                    "task_type": item["task_type"],
                    "lane": item["lane"],
                    "agent": item["agent"],
                    "mode": "remote",
                    "model": "stub",
                    "cwd": str(tmp_path),
                }
                for item in decision.get("assignments", [])
            ]
        },
    )
    rollout._selftest()
    assert "HANDOFF_DIR" not in __import__("os").environ
    assert __import__("os").environ.get("ORCH_EXPLORATION_RATE") == "0.25"


def test_offline_selftest_restores_prior_handoff_and_clears_added_rate(monkeypatch, tmp_path):
    """The selftest must restore both environment variables to their prior states."""
    monkeypatch.setenv("HANDOFF_DIR", str(tmp_path / "prior-handoff"))
    monkeypatch.delenv("ORCH_EXPLORATION_RATE", raising=False)
    monkeypatch.setattr(
        rollout.dispatcher,
        "run",
        lambda decision, **_kwargs: {
            "launched": [{"target": item["target"]} for item in decision["assignments"]]
        },
    )

    rollout._selftest()

    assert __import__("os").environ["HANDOFF_DIR"] == str(tmp_path / "prior-handoff")
    assert "ORCH_EXPLORATION_RATE" not in __import__("os").environ


def test_live_loader_and_rejected_claim_release_are_isolated(monkeypatch):
    monkeypatch.setattr(rollout.backlog, "SUPPORTED_REPOS", ["o/r"])
    monkeypatch.setattr(rollout.backlog, "strict_fetch_issues", object())
    monkeypatch.setattr(rollout.backlog, "strict_fetch_prs", object())
    monkeypatch.setattr(rollout.backlog, "load_scoped_blockers", lambda: {"hold": True})
    monkeypatch.setattr(
        rollout.backlog,
        "build_backlog",
        lambda repos, issues, prs, **kwargs: [{"target": "o/r#1", "repos": repos, **kwargs}],
    )
    assert rollout._load_backlog_payload() == {
        "source": "live",
        "items": [{"target": "o/r#1", "repos": ["o/r"], "scoped": {"hold": True}}],
    }

    calls = []
    monkeypatch.setattr(
        rollout.claims, "release", lambda target, agent: calls.append((target, agent))
    )
    rollout._release_rejected_claims(
        [{"assignment": {"target": "o/r#1", "agent": "codex"}}, {"assignment": {}}]
    )
    assert calls == [("o/r#1", "codex")]


def test_main_apply_writes_only_the_stubbed_handoff_and_reports_dispatch(
    monkeypatch, tmp_path, capsys
):
    handoff = tmp_path / "handoff"
    decision_path = handoff / "decision.json"
    monkeypatch.setenv(rollout.ENV_FLAG, "1")
    monkeypatch.setattr(rollout.router, "HANDOFF", handoff)
    monkeypatch.setattr(rollout.router, "DECISION_JSON", decision_path)
    monkeypatch.setattr(
        rollout,
        "build_rollout",
        lambda **_kwargs: {
            "eligible": True,
            "decision": {"assignments": [{"target": "o/r#1", "capability_ids": ["prior"]}]},
            "counts": {"selected": 1, "assigned": 1, "dispatched": 0},
        },
    )
    beats = []
    monkeypatch.setattr(
        rollout.capabilities,
        "production_heartbeat",
        lambda *args, **kwargs: beats.append((args, kwargs)),
    )
    monkeypatch.setattr(rollout.dispatcher, "linked_open_prs", lambda _target: [])
    monkeypatch.setattr(
        rollout.dispatcher,
        "run",
        lambda decision, **kwargs: {
            "launched": [{"target": item["target"]} for item in decision["assignments"]]
        },
    )

    assert rollout.main(["--apply", "--confirm-rollout", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["counts"]["dispatched"] == 1
    assert json.loads(decision_path.read_text())["assignments"][0]["capability_ids"] == [
        "prior",
        "range-lane-rollout",
    ]
    assert [call[0][1] for call in beats] == ["match", "invocation", "success"]


def test_main_returns_read_only_error_when_planning_fails(monkeypatch, capsys):
    monkeypatch.setattr(
        rollout, "build_rollout", lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("nope"))
    )
    assert rollout.main(["--json"]) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "nope", "read_only": True}


def test_release_rejected_claims_swallows_release_errors(monkeypatch):
    def boom(target, agent):  # noqa: ANN001
        raise RuntimeError(f"claim store down for {target}/{agent}")

    monkeypatch.setattr(rollout.claims, "release", boom)
    # Must not raise: a failed release must not abort the rollout sanitize path.
    rollout._release_rejected_claims(
        [{"assignment": {"target": "o/r#1", "agent": "codex"}}, {"assignment": {}}]
    )


def test_build_rollout_rejects_campaign_combined_with_backlog_or_non_codemod():
    campaign = {"campaign": {"id": "c1"}}
    with pytest.raises(ValueError, match="cannot be combined"):
        rollout.build_rollout(campaign=campaign, backlog_payload={"items": []})
    with pytest.raises(ValueError, match="cannot be combined"):
        rollout.build_rollout(campaign=campaign, cached_backlog=True)
    with pytest.raises(ValueError, match="supports only codemod"):
        rollout.build_rollout(campaign=campaign, task_types={"testgen"})


def test_build_rollout_releases_rejected_claims_when_not_dry_run(monkeypatch):
    released = []
    monkeypatch.setattr(
        rollout.claims, "release", lambda target, agent: released.append((target, agent))
    )
    monkeypatch.setattr(
        rollout.router,
        "plan",
        lambda *_a, **_k: {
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
                    "lane": "closer",
                    "agent": "codex",
                },
            ],
            "notes": [],
        },
    )
    monkeypatch.setattr(rollout, "_dispatch_preview", lambda decision: [])
    report = rollout.build_rollout(
        backlog_payload={
            "items": [
                {"target": "o/r#1", "task_type": "testgen", "lane": "opener"},
                {"target": "o/r#2", "task_type": "testgen", "lane": "opener"},
            ]
        },
        capacity_payload={},
        max_dispatches=2,
        dry_run=False,
    )
    assert released == [("o/r#2", "codex")]
    assert any(d.get("reason") == "unsafe_assignment_rejected" for d in report["blocked_details"])
    assert [a["target"] for a in report["decision"]["assignments"]] == ["o/r#1"]


def test_main_selftest_skips_when_codex_profile_binary_absent(monkeypatch):
    ran = []
    monkeypatch.setattr(
        rollout.env_prereq,
        "selftest_skipped",
        lambda name, reason: True,
    )
    monkeypatch.setattr(rollout, "_selftest", lambda: ran.append("ran"))
    assert rollout.main(["--selftest"]) == 0
    assert ran == []


def test_main_selftest_runs_when_prereq_present(monkeypatch):
    ran = []
    monkeypatch.setattr(
        rollout.env_prereq,
        "selftest_skipped",
        lambda name, reason: False,
    )
    monkeypatch.setattr(rollout, "_selftest", lambda: ran.append("ok"))
    assert rollout.main(["--selftest"]) == 0
    assert ran == ["ok"]


def test_build_rollout_campaign_attaches_prompts_and_capability(monkeypatch):
    monkeypatch.setattr(
        rollout.codemod_lane,
        "campaign_backlog",
        lambda campaign: {
            "source": "campaign",
            "program": {"repos": {"o/r": {}}},
            "items": [
                {
                    "target": "o/r#1",
                    "task_type": "codemod",
                    "lane": "opener",
                    "prompt": "do the codemod",
                }
            ],
        },
    )
    monkeypatch.setattr(
        rollout.router,
        "plan",
        lambda *_a, **_k: {
            "assignments": [
                {
                    "target": "o/r#1",
                    "task_type": "codemod",
                    "lane": "opener",
                    "agent": "codex",
                    "capability_ids": ["prior"],
                }
            ],
            "notes": [],
        },
    )
    monkeypatch.setattr(rollout, "_dispatch_preview", lambda decision: [])
    report = rollout.build_rollout(campaign={"campaign": {"id": "c1"}}, max_dispatches=1)
    assignment = report["decision"]["assignments"][0]
    assert assignment["prompt"] == "do the codemod"
    assert assignment["capability_ids"] == ["prior", "codemod-campaign"]
    assert report["campaign"] == {"repos": {"o/r": {}}}


def test_main_apply_blocked_and_preview_human_paths(monkeypatch, capsys):
    monkeypatch.setenv(rollout.ENV_FLAG, "1")
    monkeypatch.setattr(
        rollout,
        "build_rollout",
        lambda **_kwargs: {
            "eligible": False,
            "decision": {"assignments": []},
            "counts": {"selected": 0, "assigned": 0, "dispatched": 0},
            "blocked_reasons": ["max dispatch cap is zero"],
        },
    )
    assert rollout.main(["--apply", "--confirm-rollout", "--json"]) == 0
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["dispatch_result"] == {"count": 0, "blocked": True}

    monkeypatch.setattr(
        rollout,
        "build_rollout",
        lambda **_kwargs: {
            "eligible": True,
            "read_only": True,
            "max_dispatches": 1,
            "task_types": ["testgen"],
            "decision": {"assignments": [{"target": "o/r#1"}]},
            "counts": {"selected": 1, "assigned": 1, "dispatched": 0},
            "blocked_reasons": [],
            "blocked_details": [],
            "guards": {},
        },
    )
    assert rollout.main([]) == 0
    assert "range_lane_rollout:" in capsys.readouterr().out


def test_main_apply_records_campaign_dispatches(monkeypatch, tmp_path, capsys):
    handoff = tmp_path / "handoff"
    decision_path = handoff / "decision.json"
    campaign_path = tmp_path / "campaign.json"
    campaign_path.write_text('{"campaign": {"id": "c1"}}', encoding="utf-8")
    program_path = tmp_path / "program.json"
    written = []

    monkeypatch.setenv(rollout.ENV_FLAG, "1")
    monkeypatch.setattr(rollout.router, "HANDOFF", handoff)
    monkeypatch.setattr(rollout.router, "DECISION_JSON", decision_path)
    monkeypatch.setattr(
        rollout.codemod_lane,
        "parse_campaign_json",
        lambda _text: {"campaign": {"id": "c1", "repos": ["o/r"]}},
    )
    monkeypatch.setattr(
        rollout,
        "build_rollout",
        lambda **_kwargs: {
            "eligible": True,
            "decision": {
                "assignments": [
                    {
                        "target": "o/r#9",
                        "task_type": "codemod",
                        "lane": "opener",
                        "agent": "codex",
                        "capability_ids": [],
                    }
                ]
            },
            "counts": {"selected": 1, "assigned": 1, "dispatched": 0},
            "campaign": {"repos": {"o/r": {"target": "o/r#9"}}},
        },
    )
    monkeypatch.setattr(rollout.capabilities, "production_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(rollout.dispatcher, "linked_open_prs", lambda _target: [])
    monkeypatch.setattr(
        rollout.dispatcher,
        "run",
        lambda decision, **kwargs: {
            "launched": [{"target": "o/r#9", "agent": "codex"}],
        },
    )
    monkeypatch.setattr(rollout.codemod_lane, "campaign_program_path", lambda _c: program_path)
    monkeypatch.setattr(
        rollout.codemod_lane,
        "_write_program",
        lambda path, payload: written.append((path, payload)),
    )

    assert (
        rollout.main(
            [
                "--apply",
                "--confirm-rollout",
                "--record-campaign",
                "--campaign",
                str(campaign_path),
                "--json",
            ]
        )
        == 0
    )
    assert written and written[0][0] == program_path
    repos = written[0][1]["repos"]
    assert repos["o/r"]["dispatches"] == [{"target": "o/r#9", "agent": "codex"}]
    assert json.loads(capsys.readouterr().out)["counts"]["dispatched"] == 1


NOW = 1_796_569_200  # 2026-12-06


def _cached(age_days: float, items: list[dict] | None = None) -> dict:
    return {
        "source": "cached",
        "generated_at": NOW - int(age_days * 86400),
        "items": items or [],
    }


def test_a_fresh_cache_is_planned_from_without_a_live_read(monkeypatch):
    monkeypatch.setattr(rollout, "_cached_backlog_payload", lambda: _cached(1))
    monkeypatch.setattr(
        rollout, "_live_backlog_payload", lambda: pytest.fail("fresh cache must not go live")
    )
    payload = rollout._load_backlog_payload(cached=True, now=NOW)
    assert payload["source"] == "cached" and payload["cache_age_s"] == 86400
    assert "stale" not in payload


def test_a_stale_cache_is_replaced_by_the_live_backlog(monkeypatch):
    """2026-12-06: the daily preview planned from a backlog.json generated 80 days earlier."""
    monkeypatch.setattr(rollout, "_cached_backlog_payload", lambda: _cached(80))
    live_item = {"target": "o/r#9", "task_type": "testgen", "lane": "opener"}
    monkeypatch.setattr(
        rollout, "_live_backlog_payload", lambda: {"source": "live", "items": [live_item]}
    )
    payload = rollout._load_backlog_payload(cached=True, now=NOW)
    assert payload["source"] == "live" and payload["items"] == [live_item]
    assert payload["replaced_stale_cache"] == {"source": "cached", "age_s": 80 * 86400}


def test_a_stale_cache_with_a_failed_live_read_blocks_and_names_what_clears_it(monkeypatch):
    stale_item = {"target": "o/r#1", "task_type": "testgen", "lane": "opener"}
    monkeypatch.setattr(rollout, "_cached_backlog_payload", lambda: _cached(80, [stale_item]))

    def gh_down():
        raise RuntimeError("gh: API rate limit exceeded")

    monkeypatch.setattr(rollout, "_live_backlog_payload", gh_down)
    monkeypatch.setattr(rollout.time, "time", lambda: NOW)
    monkeypatch.setattr(
        rollout.router, "plan", lambda *a, **k: pytest.fail("a stale snapshot must not be planned")
    )
    out = rollout.build_rollout(cached_backlog=True, capacity_payload={}, max_dispatches=1)
    assert out["eligible"] is False and out["counts"]["selected"] == 0
    first = out["blocked_reasons"][0]
    assert "80 days old" in first and "ORCH_DISPATCH_LANE=1" in first, first
    assert "rate limit" in first
    assert out["backlog_cache_age_s"] == 80 * 86400
    assert out["blocked_details"][0]["reason"] == "stale_cached_backlog"


def test_cache_age_at_exact_seven_day_boundary_is_fresh(monkeypatch):
    """Exact 7-day boundary (604800s) should be considered fresh, not stale."""
    exact_boundary = {
        "source": "cached",
        "generated_at": NOW - 604800,  # exactly 7 days = 604800 seconds
        "items": [{"target": "o/r#1", "task_type": "testgen", "lane": "opener"}],
    }
    monkeypatch.setattr(rollout, "_cached_backlog_payload", lambda: exact_boundary)
    monkeypatch.setattr(
        rollout,
        "_live_backlog_payload",
        lambda: pytest.fail("exact boundary should not trigger live read"),
    )
    payload = rollout._load_backlog_payload(cached=True, now=NOW)
    assert payload["source"] == "cached"
    assert payload["cache_age_s"] == 604800
    assert "stale" not in payload


def test_cache_age_fractional_second_over_boundary_triggers_live(monkeypatch):
    """A fractional second over 7 days should be stale and trigger live fallback."""
    over_boundary = {
        "source": "cached",
        "generated_at": NOW - 604800.5,  # 0.5 seconds over the boundary
        "items": [{"target": "o/r#1", "task_type": "testgen", "lane": "opener"}],
    }
    monkeypatch.setattr(rollout, "_cached_backlog_payload", lambda: over_boundary)
    live_item = {"target": "o/r#9", "task_type": "testgen", "lane": "opener"}
    monkeypatch.setattr(
        rollout, "_live_backlog_payload", lambda: {"source": "live", "items": [live_item]}
    )
    payload = rollout._load_backlog_payload(cached=True, now=NOW)
    assert payload["source"] == "live"
    assert payload["items"] == [live_item]
    assert payload["replaced_stale_cache"]["age_s"] == 604800  # age is rounded int


def test_cache_age_unreadable_timestamp_triggers_live(monkeypatch):
    """Boolean and non-finite timestamps trigger live fallback with an unknown age."""

    for bad_stamp in [True, False, float("nan"), float("inf"), float("-inf"), 10**400, NOW + 1]:
        unreadable = {
            "source": "cached",
            "generated_at": bad_stamp,
            "items": [],
        }
        monkeypatch.setattr(rollout, "_cached_backlog_payload", lambda: unreadable)
        live_item = {"target": "o/r#9", "task_type": "testgen", "lane": "opener"}
        monkeypatch.setattr(
            rollout, "_live_backlog_payload", lambda: {"source": "live", "items": [live_item]}
        )
        payload = rollout._load_backlog_payload(cached=True, now=NOW)
        assert (
            payload["source"] == "live"
        ), f"Unreadable stamp {bad_stamp!r} should trigger fallback"
        assert payload["items"] == [live_item]
        assert payload["replaced_stale_cache"] == {"source": "cached", "age_s": None}


def test_stale_cached_backlog_block_appears_before_zero_cap_block(monkeypatch):
    """When both stale cache and zero cap apply, stale_cached_backlog should be first in blocked_reasons."""
    stale_item = {"target": "o/r#1", "task_type": "testgen", "lane": "opener"}
    monkeypatch.setattr(rollout, "_cached_backlog_payload", lambda: _cached(80, [stale_item]))

    def gh_down():
        raise RuntimeError("gh: API rate limit exceeded")

    monkeypatch.setattr(rollout, "_live_backlog_payload", gh_down)
    monkeypatch.setattr(rollout.time, "time", lambda: NOW)

    out = rollout.build_rollout(cached_backlog=True, capacity_payload={}, max_dispatches=0)
    assert out["eligible"] is False
    assert out["counts"]["selected"] == 0
    # stale_cached_backlog should be the first reason
    assert out["blocked_details"][0]["reason"] == "stale_cached_backlog"
    # Since 2026-12-06 the opener-core source sits between them (absent in this sandbox, so it is
    # a named block of its own); the order that matters is stale first, zero-cap after.
    reasons = [d["reason"] for d in out["blocked_details"]]
    assert reasons.index("max_dispatch_cap_zero") > 0, reasons
    assert "opener_source_unreadable" in reasons, reasons
    # stale_cached_backlog should be first in blocked_reasons list
    assert "cached backlog" in out["blocked_reasons"][0]


def test_deferred_stale_preview_uses_gh_defer_reason(monkeypatch):
    """A stale cache reports the preflight deferral as the reason it blocked."""
    stale_item = {"target": "o/r#1", "task_type": "testgen", "lane": "opener"}
    monkeypatch.setattr(rollout, "_cached_backlog_payload", lambda: _cached(80, [stale_item]))

    monkeypatch.setattr(
        rollout, "_live_backlog_payload", lambda: pytest.fail("a deferred preview must not fetch")
    )
    monkeypatch.setattr(rollout.time, "time", lambda: NOW)

    # Test with gh_defer_reason provided
    defer_reason = (
        "gh rate-limited until 2100-01-01T00:00:00Z: GitHub-dependent steps defer, local steps run"
    )
    out = rollout.build_rollout(
        cached_backlog=True, capacity_payload={}, max_dispatches=1, gh_defer_reason=defer_reason
    )
    assert out["eligible"] is False
    assert out["counts"]["selected"] == 0
    assert out["blocked_details"][0]["reason"] == "stale_cached_backlog"
    # The live_error should contain the gh_defer_reason
    assert "rate-limited until 2100" in out["blocked_reasons"][0]


def test_deferred_stale_preview_live_fetcher_remains_uncalled(monkeypatch):
    """A stale cache never triggers a live fetch while GitHub reads are deferred."""
    stale_item = {"target": "o/r#1", "task_type": "testgen", "lane": "opener"}
    monkeypatch.setattr(rollout, "_cached_backlog_payload", lambda: _cached(80, [stale_item]))

    live_calls = []

    def mock_live():
        live_calls.append("called")
        raise RuntimeError("gh: API rate limit exceeded")

    monkeypatch.setattr(rollout, "_live_backlog_payload", mock_live)
    monkeypatch.setattr(rollout.time, "time", lambda: NOW)

    defer_reason = (
        "gh rate-limited until 2100-01-01T00:00:00Z: GitHub-dependent steps defer, local steps run"
    )
    out = rollout.build_rollout(
        cached_backlog=True, capacity_payload={}, max_dispatches=1, gh_defer_reason=defer_reason
    )
    assert len(live_calls) == 0
    assert out["eligible"] is False
    assert out["blocked_details"][0]["reason"] == "stale_cached_backlog"
    # The live_error should use the gh_defer_reason
    assert "rate-limited until 2100" in out["blocked_reasons"][0]


def test_stale_cache_gh_failure_propagates_to_stale_cached_backlog_block(monkeypatch, tmp_path):
    cache_path = tmp_path / "handoff" / "backlog.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    stale_item = {"target": "o/r#1", "task_type": "testgen", "lane": "opener"}
    cache_path.write_text(json.dumps(_cached(80, [stale_item])), encoding="utf-8")
    # _cached_backlog_payload's default path is bound at import time; route through the isolated file.
    read_cached = rollout._cached_backlog_payload
    monkeypatch.setattr(rollout, "_cached_backlog_payload", lambda p=cache_path: read_cached(p))
    monkeypatch.setattr(rollout.backlog, "SUPPORTED_REPOS", ["o/r"])
    monkeypatch.setattr(rollout.time, "time", lambda: NOW)

    def gh_rate_limited(*_args, **_kwargs):
        return type(
            "Completed",
            (),
            {"returncode": 1, "stderr": "API rate limit exceeded", "stdout": ""},
        )()

    monkeypatch.setattr(rollout.backlog.subprocess, "run", gh_rate_limited)
    monkeypatch.setattr(
        rollout.router, "plan", lambda *a, **k: pytest.fail("a stale snapshot must not be planned")
    )
    out = rollout.build_rollout(cached_backlog=True, capacity_payload={}, max_dispatches=1)
    assert out["eligible"] is False and out["counts"]["selected"] == 0
    first = out["blocked_reasons"][0]
    assert "80 days old" in first and "ORCH_DISPATCH_LANE=1" in first, first
    assert "rate limit" in first
    assert out["backlog_cache_age_s"] == 80 * 86400
    assert out["blocked_details"][0]["reason"] == "stale_cached_backlog"


def test_strict_gh_timeout_becomes_a_reported_runtime_error(monkeypatch):
    """A gh timeout on the strict path is a RuntimeError, which main() reports as JSON."""
    import subprocess

    def slow(*_a, **_k):
        raise subprocess.TimeoutExpired(cmd="gh", timeout=60)

    monkeypatch.setattr(rollout.backlog.subprocess, "run", slow)
    with pytest.raises(RuntimeError, match="timed out"):
        rollout.backlog.strict_fetch_issues("o/r")
