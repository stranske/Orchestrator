"""The six-number fleet section: every figure carries its denominator, bots and the owner are excluded,
and what the Brain cannot answer is named as unmeasured rather than printed as zero."""

from __future__ import annotations

import time

import pytest

import feedback
import fleet_shapes
import observability_dashboard
import periodic_report


@pytest.fixture
def brain(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    return tmp_path


def _run(
    rid,
    agent,
    *,
    days_ago,
    merged=True,
    durability="durable",
    verifier="PASS",
    tokens=50_000,
    usd=1.0,
    source=None,
    cost_source="ledger",
):
    ts = int(time.time()) - days_ago * 86400
    feedback.record_run(
        rid,
        f"o/r#{rid}",
        "implement",
        agent,
        mode="remote",
        ts=ts,
        source="keepalive",
        routing_metadata={"attribution_source": source} if source else None,
    )
    feedback.record_outcome(
        rid,
        adjudicated_verdict="PASS",
        verifier_verdict=verifier,
        merged=merged,
        durability=durability,
    )
    # `cost_source` is the `costs.source` tag (ccusage/langsmith/ledger) — unrelated to `source`
    # above, which is routing-metadata attribution (bot/human). Default "ledger" matches
    # `record_cost`'s own default, so every pre-existing call site here is unaffected.
    feedback.record_cost(rid, tokens_in=tokens, tokens_out=0, cost_usd=usd, source=cost_source)


def test_fleet_six_numbers_and_exclusions(brain):
    _run("c1", "codex", days_ago=2)
    _run("c2", "codex", days_ago=10, durability="broke_later", verifier="FAIL")
    _run("c3", "codex", days_ago=12)
    _run("u1", "cursor", days_ago=3, tokens=200, usd=0.01)
    _run("n1", "none", days_ago=4, verifier="")  # agent work, unattributed
    _run("b1", "none", days_ago=1, source="bot:template-sync")
    _run("h1", "none", days_ago=1, source="human")
    s = periodic_report._fleet_six_summary()
    w7, w28 = s["windows"]["7"], s["windows"]["28"]
    assert w7["merged_per_day"] == {
        "value": round(3 / 7, 2),
        "merged": 3,
        "merged_including_bots_and_owner": 5,
    }
    assert w28["merged_per_day"]["merged"] == 5
    assert w7["verifier_pass_rate"] == {
        "value": 1.0,
        "passed": 2,
        "with_verdict": 2,
        "merged_without_verdict": 1,
    }
    assert (
        w28["verifier_pass_rate"]["passed"] == 3 and w28["verifier_pass_rate"]["with_verdict"] == 4
    )
    assert w28["broke_later_by_agent"] == {"codex": {"resolved": 2, "bad": 1, "bad_rate": 0.5}}
    assert "unmeasured" in w7["broke_later_by_agent"]
    assert w28["cost_per_merged_by_agent"]["codex"]["merged"] == 3
    assert w28["cost_per_merged_by_agent"]["cursor"]["telemetry"].startswith("implausible")
    assert "none" not in {a for a in w28["cost_per_merged_by_agent"] if a in ("bot", "human")}
    assert w7["unattributed_share"] == {"value": round(1 / 3, 3), "unresolved": 1, "merged": 3}
    assert (
        s["time_to_merge"]["value"] is None
        and "no merge timestamp" in s["time_to_merge"]["unmeasured"]
    )
    lines = periodic_report.render_fleet_six(s)
    assert (
        lines[1]
        == "FLEET-6 verifier pass rate: 7d 100.0% (2/2) of 3 merged agent runs, 1 without a result"
        " | 28d 75.0% (3/4) of 5 merged agent runs, 1 without a result"
    )
    assert "without a result" not in lines[4]
    assert "merged agent runs" not in lines[4]


def test_render_and_markdown(brain):
    _run("c1", "codex", days_ago=2)
    s = periodic_report._fleet_six_summary()
    lines = periodic_report.render_fleet_six(s)
    assert len(lines) == 6 and all(line.startswith("FLEET-6 ") for line in lines)
    assert "time-to-merge: unmeasured" in lines[5]
    path = periodic_report.write_fleet_six_md(s)
    assert path == brain / "fleet-six.md"
    text = path.read_text()
    assert text.startswith("# Fleet six") and text.count("- FLEET-6") == 6


def test_empty_brain_is_named_not_zeroed(brain):
    s = periodic_report._fleet_six_summary()
    w7 = s["windows"]["7"]
    assert w7["merged_per_day"]["merged"] == 0
    assert (
        w7["verifier_pass_rate"]["value"] is None
        and "no verifier verdict" in w7["verifier_pass_rate"]["unmeasured"]
    )
    assert "unmeasured" in w7["broke_later_by_agent"]
    assert w7["unattributed_share"]["value"] is None
    lines = periodic_report.render_fleet_six(s)
    assert any("unmeasured" in line for line in lines[1:5])


def test_time_to_merge_reads_the_shape_facts(brain):
    now = int(time.time())
    _run("1", "codex", days_ago=1)
    _run("2", "codex", days_ago=2)
    fleet_shapes.save_facts(
        brain,
        {
            "o/r#1": {"created_ts": now - 86400 - 7200, "merged_ts": now - 86400},
            "o/r#2": {"created_ts": now - 2 * 86400 - 14400, "merged_ts": now - 2 * 86400},
        },
        now=now,
    )
    summary = periodic_report._fleet_six_summary(now=now)["time_to_merge"]["windows"]["7"]
    assert summary["codex"] == {
        "median_hours": 3.0,
        "p90_hours": 3.8,
        "n_with_facts": 2,
        "n_merged": 2,
    }
    assert (
        "codex median 3.0 h, p90 3.8 h (2/2 facts)"
        in periodic_report.render_fleet_six(periodic_report._fleet_six_summary(now=now))[5]
    )
    _run("3", "codex", days_ago=3)
    partial = periodic_report._fleet_six_summary(now=now)["time_to_merge"]["windows"]["7"]
    assert partial["codex"]["n_with_facts"] == 2
    assert partial["codex"]["n_merged"] == 3


def test_time_to_merge_names_the_absence_without_a_cache(brain):
    _run("c1", "codex", days_ago=1)
    summary = periodic_report._fleet_six_summary()
    assert "no merge timestamp" in summary["time_to_merge"]["unmeasured"]
    assert "time-to-merge: unmeasured" in periodic_report.render_fleet_six(summary)[5]


def test_time_to_merge_handles_unmeasured_second_window(brain):
    section = {
        "windows": {"7": {}, "28": {}},
        "time_to_merge": {
            "windows": {
                "7": {
                    "codex": {
                        "median_hours": 2.0,
                        "p90_hours": 2.0,
                        "n_with_facts": 1,
                        "n_merged": 1,
                    }
                },
                "28": {"value": None, "unmeasured": "facts unavailable"},
            }
        },
    }
    assert "28d unmeasured (facts unavailable)" in periodic_report.render_fleet_six(section)[5]


def test_time_to_merge_uses_one_facts_snapshot(brain, monkeypatch):
    now = int(time.time())
    _run("4", "codex", days_ago=1)
    fleet_shapes.save_facts(
        brain,
        {"o/r#4": {"created_ts": now - 86400 - 7200, "merged_ts": now - 86400}},
        now=now,
    )
    load = fleet_shapes.load_facts
    reads = []

    def count_load(state_dir):
        reads.append(state_dir)
        return load(state_dir)

    monkeypatch.setattr(fleet_shapes, "load_facts", count_load)
    summary = periodic_report._fleet_six_summary(now=now)["time_to_merge"]["windows"]
    assert len(reads) == 1
    assert summary["7"]["codex"]["median_hours"] == 2.0
    assert summary["28"]["codex"]["median_hours"] == 2.0


def test_cost_per_merged_uses_one_cost_scale(brain):
    """$/merged must rest on feedback.COMPLETE_COST_SOURCES alone (2026-09-22) — the same scale
    the route-weight learners use since PR #320 — never a blend with a LangSmith per-call trace
    or a bare ledger row. Unfiltered, 3 merged codex runs (two $1.00 ccusage rows, one $0.04
    langsmith row) sum to $2.04 over 3 merges = $0.68/merged: a real number, but priced on two
    different scales at once. Filtered to the two ccusage rows alone: $2.00/2 = $1.00/merged,
    with coverage (2 complete rows of 3 merged runs = 67%) printed beside it, never folded in.
    """
    _run("s1", "codex", days_ago=1, usd=1.0, cost_source="ccusage")
    _run("s2", "codex", days_ago=1, usd=1.0, cost_source="ccusage")
    _run("s3", "codex", days_ago=1, usd=0.04, cost_source="langsmith")
    s = periodic_report._fleet_six_summary()
    cell = s["windows"]["28"]["cost_per_merged_by_agent"]["codex"]
    assert cell["merged"] == 3, cell
    assert cell["complete_rows"] == 2, cell
    assert cell["coverage"] == round(2 / 3, 4), cell
    assert cell["usd_per_merged"] == 1.00, cell
    assert "unmeasured" not in cell, cell

    lines = periodic_report.render_fleet_six(s)
    cost_line = next(line for line in lines if line.startswith("FLEET-6 cost per merged"))
    assert "codex $1.00/merged (3 merged, coverage 67%)" in cost_line, cost_line
    assert "0.68" not in cost_line, cost_line


def test_cost_per_merged_below_coverage_floor_is_unmeasured(brain):
    """feedback.MIN_COST_COVERAGE is 0.25. One ccusage row of 5 merged runs is 20% coverage —
    genuinely under the floor (not the 1-of-4 = 25% boundary, which would equal it rather than
    fall short) — so the report must print `unmeasured` naming the shortfall instead of a dollar
    figure computed from a single priced row standing in for four unpriced ones."""
    _run("u1", "codex", days_ago=1, usd=2.0, cost_source="ccusage")
    for rid in ("u2", "u3", "u4", "u5"):
        _run(rid, "codex", days_ago=1)  # cost_source defaults to "ledger" — partial, excluded

    s = periodic_report._fleet_six_summary()
    cell = s["windows"]["28"]["cost_per_merged_by_agent"]["codex"]
    assert cell["merged"] == 5, cell
    assert cell["complete_rows"] == 1, cell
    assert cell["coverage"] == round(1 / 5, 4), cell
    assert cell["usd_per_merged"] is None, cell
    assert "coverage 20% < 25%" in cell["unmeasured"], cell

    lines = periodic_report.render_fleet_six(s)
    cost_line = next(line for line in lines if line.startswith("FLEET-6 cost per merged"))
    assert "codex unmeasured (coverage 20% < 25%" in cost_line, cost_line


def test_cost_per_merged_excludes_invalid_prices_and_unmerged_runs(brain):
    """Coverage and dollars use the same positive-price, merged-run cohort."""
    _run("m1", "codex", days_ago=1, usd=1.0, cost_source="ccusage")
    _run("m2", "codex", days_ago=1, usd=None, cost_source="ccusage")
    _run("m3", "codex", days_ago=1, usd=0.0, cost_source="ccusage")
    _run("m4", "codex", days_ago=1, usd=-1.0, cost_source="ccusage")
    _run("u1", "codex", days_ago=1, merged=False, usd=100.0, cost_source="ccusage")

    cell = periodic_report._fleet_six_summary()["windows"]["28"]["cost_per_merged_by_agent"][
        "codex"
    ]
    assert cell["merged"] == 4, cell
    assert cell["complete_rows"] == 1, cell
    assert cell["coverage"] == 0.25, cell
    assert cell["usd"] == 1.0, cell
    assert cell["usd_per_merged"] == 1.0, cell
    assert "unmeasured" not in cell, cell


def test_the_pass_rate_names_the_merges_without_a_result():
    section = {
        "windows": {
            "7": {
                "verifier_pass_rate": {
                    "value": round(78 / 143, 3),
                    "passed": 78,
                    "with_verdict": 143,
                    "merged_without_verdict": 991,
                },
                "unattributed_share": {
                    "value": 0.1,
                    "unresolved": 1,
                    "merged": 10,
                },
            },
            "28": {
                "verifier_pass_rate": {
                    "value": round(300 / 400, 3),
                    "passed": 300,
                    "with_verdict": 400,
                    "merged_without_verdict": 2100,
                },
                "unattributed_share": {
                    "value": 0.2,
                    "unresolved": 2,
                    "merged": 10,
                },
            },
        }
    }
    lines = periodic_report.render_fleet_six(section)
    pass_line = lines[1]
    assert "54.5% (78/143)" in pass_line
    assert "of 1,134 merged agent runs, 991 without a result" in pass_line
    assert "1,134" in pass_line
    assert "991" in pass_line
    assert "28d 75.0% (300/400) of 2,500 merged agent runs, 2,100 without a result" in pass_line
    unattributed_line = lines[4]
    assert "10.0% (1/10)" in unattributed_line
    assert "20.0% (2/10)" in unattributed_line
    assert "without a result" not in unattributed_line
    assert "merged agent runs" not in unattributed_line


def test_pass_rate_rendering_edge_cases():
    section = {
        "windows": {
            "7": {
                "verifier_pass_rate": {
                    "value": 1.0,
                    "passed": 4,
                    "with_verdict": 4,
                    "merged_without_verdict": 0,
                },
            },
            "28": {
                "verifier_pass_rate": {
                    "value": None,
                    "unmeasured": "no verifier verdict on any of 5 merged runs",
                },
            },
        }
    }
    pass_line = periodic_report.render_fleet_six(section)[1]
    assert (
        pass_line
        == "FLEET-6 verifier pass rate: 7d 100.0% (4/4) of 4 merged agent runs, 0 without a result"
        " | 28d unmeasured (no verifier verdict on any of 5 merged runs)"
    )

    legacy = {
        "windows": {
            "7": {
                "verifier_pass_rate": {"value": 0.5, "passed": 1, "with_verdict": 2},
            },
            "28": {},
        }
    }
    assert (
        periodic_report.render_fleet_six(legacy)[1]
        == "FLEET-6 verifier pass rate: 7d 50.0% (1/2) | 28d unmeasured"
    )


def test_a_rare_kind_of_failure_is_not_crowded_out(brain):
    now = int(time.time())
    for i in range(2):
        rid = f"renovate-old-{i}"
        feedback.record_run(
            rid,
            f"o/r#{100 + i}",
            "implement",
            "none",
            pr_number=100 + i,
            ts=now - 7200 - i,
            source="keepalive",
            assignment="none",
            work_type="renovate",
        )
        feedback.record_outcome(
            rid,
            adjudicated_verdict="",
            merged=False,
            durability="abandoned",
            notes="fixture older renovate failure",
        )
    for i in range(60):
        rid = f"sync-new-{i}"
        feedback.record_run(
            rid,
            f"o/r#{200 + i}",
            "implement",
            "none",
            pr_number=200 + i,
            ts=now - 100 - i,
            source="keepalive",
            assignment="none",
            work_type="sync",
        )
        feedback.record_outcome(
            rid,
            adjudicated_verdict="",
            merged=False,
            durability="abandoned",
            notes="fixture sync failure",
        )
    feedback.record_run(
        "sync-dup-closed",
        "o/r#999",
        "implement",
        "none",
        pr_number=999,
        ts=now - 10,
        source="keepalive",
        assignment="none",
        work_type="sync",
    )
    feedback.record_outcome(
        "sync-dup-closed",
        adjudicated_verdict="",
        merged=False,
        durability="abandoned",
        notes="Closing as a duplicate of #200",
    )

    summary = periodic_report._process_improvement_summary(30)
    signals = {row["work_type"]: row for row in summary["signals"]}
    rollup = {row["work_type"]: row for row in summary["work_type_rollup"]}
    non_agent = {row["work_type"]: row for row in summary["non_agent_by_work_type"]}

    assert set(signals) == {"sync", "renovate"}, signals
    assert signals["sync"]["failure_count"] == 60, signals["sync"]
    assert len(signals["sync"]["examples"]) == 50, signals["sync"]
    assert signals["sync"]["examples_omitted"] == 10, signals["sync"]
    assert signals["renovate"]["failure_count"] == 2, signals["renovate"]
    assert len(signals["renovate"]["examples"]) == 2, signals["renovate"]
    assert signals["renovate"]["examples_omitted"] == 0, signals["renovate"]

    assert rollup["sync"]["durability_failures"] == 60, rollup["sync"]
    assert rollup["renovate"]["durability_failures"] == 2, rollup["renovate"]
    assert non_agent["sync"]["durability_failures"] == 60, non_agent["sync"]
    assert non_agent["renovate"]["durability_failures"] == 2, non_agent["renovate"]

    assert summary["suppressed_process_failure_count"] == 1
    assert summary["suppressed_process_failures_omitted"] == 0
    assert len(summary["suppressed_process_failures"]) == 1
    assert summary["suppressed_process_failures"][0]["run_id"] == "sync-dup-closed"

    human = periodic_report.format_human(
        {
            "db_path": str(feedback.DB_PATH),
            "window_days": 30,
            "dataset": {"route_weights_version": None, "table_counts": {}},
            "route_weights": {"tasks": []},
            "outcomes": {
                "window_days": 30,
                "total": 0,
                "rollup": {},
                "by_task_agent_verdict": [],
            },
            "process_improvement": summary,
            "costs_traces": {
                "window_days": 30,
                "costs_by_source": [],
                "trace_status_counts": [],
                "traces_by_source": [],
            },
            "evidence": {
                "window_days": 30,
                "open_gaps_by_recurrence": [],
                "proposals": [],
                "evidence_types": {"counts_by_status": {}},
            },
            "dry_seams": {"overall": "pass", "checks": []},
            "hypotheses": {"status_counts": {}, "hypotheses": []},
        }
    )
    assert "sync failures=60 examples_omitted=10:" in human, human
    assert "renovate failures=2:" in human, human


def test_suppressed_process_failures_and_dashboard_alerts_stay_bounded(brain):
    now = int(time.time())
    for i in range(55):
        rid = f"sync-dup-{i}"
        feedback.record_run(
            rid,
            f"o/r#{300 + i}",
            "implement",
            "none",
            pr_number=300 + i,
            ts=now - 10 - i,
            source="keepalive",
            assignment="none",
            work_type="sync",
        )
        feedback.record_outcome(
            rid,
            adjudicated_verdict="",
            merged=False,
            durability="abandoned",
            notes=f"Closing as a duplicate of #{200 + i}",
        )
    for i in range(10):
        rid = f"sync-fail-{i}"
        feedback.record_run(
            rid,
            f"o/r#{400 + i}",
            "implement",
            "none",
            pr_number=400 + i,
            ts=now - 200 - i,
            source="keepalive",
            assignment="none",
            work_type="sync",
        )
        feedback.record_outcome(
            rid,
            adjudicated_verdict="",
            merged=False,
            durability="abandoned",
            notes="fixture sync failure",
        )

    summary = periodic_report._process_improvement_summary(30)
    assert summary["suppressed_process_failure_count"] == 55, summary
    assert len(summary["suppressed_process_failures"]) == 50, summary
    assert summary["suppressed_process_failures_omitted"] == 5, summary
    assert summary["signals"][0]["failure_count"] == 10, summary["signals"]
    assert len(summary["signals"][0]["examples"]) == 10, summary["signals"]

    minimal_report = {
        "db_path": str(feedback.DB_PATH),
        "window_days": 30,
        "dataset": {"route_weights_version": None, "table_counts": {}},
        "route_weights": {"tasks": []},
        "outcomes": {
            "window_days": 30,
            "total": 0,
            "rollup": {},
            "by_task_agent_verdict": [],
        },
        "process_improvement": summary,
        "costs_traces": {
            "window_days": 30,
            "costs_by_source": [],
            "trace_status_counts": [],
            "traces_by_source": [],
        },
        "evidence": {
            "window_days": 30,
            "open_gaps_by_recurrence": [],
            "proposals": [],
            "evidence_types": {"counts_by_status": {}},
        },
        "dry_seams": {"overall": "pass", "checks": []},
        "hypotheses": {"status_counts": {}, "hypotheses": []},
    }
    human = periodic_report.format_human(minimal_report)
    assert "suppressed=55 suppressed_examples_omitted=5" in human, human

    dash_process = observability_dashboard._process_improvement(minimal_report)
    assert dash_process["suppressed_process_failure_count"] == 55, dash_process
    assert len(dash_process["suppressed_process_failures"]) == 50, dash_process
    assert dash_process["suppressed_process_failures_omitted"] == 5, dash_process

    alerts = observability_dashboard._build_alerts(
        {},
        {"agents": []},
        {"steps": []},
        {},
        {},
        dash_process,
        {},
        minimal_report,
    )
    sync_alert = next(alert for alert in alerts if alert["key"] == "process_sync")
    assert len(sync_alert["detail"]["examples"]) == 5, sync_alert
