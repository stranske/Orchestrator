"""CI wall-time section of the weekly sweep: runs over ten minutes, attributed by phase."""

from __future__ import annotations

import json

import switch_review as review

NOW = 1_794_430_000


def _ts(offset_s: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(NOW + offset_s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _job(name, created, started, done, steps):
    return {
        "name": name,
        "created_at": _ts(created),
        "started_at": _ts(started) if started is not None else None,
        "completed_at": _ts(done) if done is not None else None,
        "steps": [{"name": n, "started_at": _ts(a), "completed_at": _ts(b)} for n, a, b in steps],
    }


def test_the_slowest_job_is_split_into_queue_tests_upload_and_other():
    phases = review.ci_job_phases(
        [
            _job("fast", -600, -590, -500, [("Run the instrumented shard", -590, -520)]),
            _job(
                "pytest + coverage shard 1/6",
                -3000,
                -1800,
                -1000,
                [
                    ("Run the instrumented shard", -1790, -1720),
                    ("Upload printed summary, gate verdicts and worker coverage", -1720, -1090),
                ],
            ),
            _job("still queued", -100, None, None, []),
        ]
    )
    assert phases["job"] == "pytest + coverage shard 1/6"
    assert phases["queue"] == 1200 and phases["tests"] == 70 and phases["upload"] == 630
    assert phases["dominant"] == "queue"


def test_runs_over_ten_minutes_are_counted_and_unreadable_repos_are_unmeasured():
    runs = {
        "workflow_runs": [
            {
                "id": 1,
                "name": "CI",
                "run_attempt": 1,
                "run_started_at": _ts(-3000),
                "created_at": _ts(-3000),
                "updated_at": _ts(-1000),
            },
            {
                "id": 2,
                "name": "CI",
                "run_attempt": 1,
                "run_started_at": _ts(-700),
                "created_at": _ts(-700),
                "updated_at": _ts(-500),
            },
        ]
    }
    jobs = {"jobs": [_job("shard", -3000, -2900, -1000, [("Upload x", -2800, -1100)])]}

    def gh(args, **_kw):
        path = args[1]
        if path.startswith("repos/o/broken"):
            return False, "", "unmeasured: HTTP 502"
        if path.endswith("/actions/workflows?per_page=100"):
            return (
                True,
                json.dumps({"workflows": [{"id": 9, "name": "CI"}, {"id": 8, "name": "Lint"}]}),
                "",
            )
        if "/workflows/9/runs" in path:
            return True, json.dumps(runs), ""
        if "/attempts/1/jobs" in path:
            return True, json.dumps(jobs), ""
        raise AssertionError(path)

    data = review.ci_walltime(now=NOW, gh_fn=gh, repos=["o/good", "o/broken"])
    assert data["runs"] == 2 and data["over_limit"] == 1
    assert (
        data["slowest"][0]["run_id"] == 1 and data["slowest"][0]["phases"]["dominant"] == "upload"
    )
    assert "o/broken" in data["unreadable"]
    text = "\n".join(review.render_ci_walltime(data))
    assert "1 of 2 completed runs over 10 min" in text and "unmeasured repos: o/broken" in text
    assert "mostly upload" in text


def _api_page(path: str) -> int:
    for segment in path.partition("?")[2].split("&"):
        if segment.startswith("page="):
            return int(segment[5:])
    return 1


def test_ci_walltime_says_how_many_runs_it_read():
    def run_row(run_id: int, offset: int) -> dict:
        return {
            "id": run_id,
            "name": "CI",
            "run_attempt": 1,
            "run_started_at": _ts(offset),
            "created_at": _ts(offset),
            "updated_at": _ts(offset + 60),
        }

    page1 = {"total_count": 101, "workflow_runs": [run_row(i, -1000 - i) for i in range(1, 101)]}
    page2 = {"total_count": 101, "workflow_runs": [run_row(101, -2000)]}

    def gh(args, **_kw):
        path = args[1]
        if path.endswith("/actions/workflows?per_page=100"):
            return (
                True,
                json.dumps({"workflows": [{"id": 9, "name": "CI"}, {"id": 8, "name": "Gate"}]}),
                "",
            )
        if "/runs" in path:  # the second workflow has a second page too
            page = _api_page(path)
            if page == 1:
                return True, json.dumps(page1), ""
            if page == 2:
                return True, json.dumps(page2), ""
            return True, json.dumps({"total_count": 101, "workflow_runs": []}), ""
        raise AssertionError(path)

    data = review.ci_walltime(now=NOW, gh_fn=gh, repos=["o/good"])
    assert data["runs"] == 202 and data["runs_total"] == 202
    text = "\n".join(review.render_ci_walltime(data))
    assert "read 202 of 202 reported by GitHub" in text


def test_ci_walltime_counts_fetched_runs_without_usable_timestamps():
    runs = {
        "total_count": 2,
        "workflow_runs": [
            {
                "id": 1,
                "name": "CI",
                "run_attempt": 1,
                "run_started_at": _ts(-700),
                "created_at": _ts(-700),
                "updated_at": _ts(-200),
            },
            {
                "id": 2,
                "name": "CI",
                "run_attempt": 1,
                "run_started_at": _ts(-900),
                "created_at": _ts(-900),
                "updated_at": None,
            },
        ],
    }

    def gh(args, **_kw):
        path = args[1]
        if path.endswith("/actions/workflows?per_page=100"):
            return (
                True,
                json.dumps({"workflows": [{"id": 9, "name": "CI"}]}),
                "",
            )
        if "/workflows/9/runs" in path:
            return True, json.dumps(runs), ""
        raise AssertionError(path)

    data = review.ci_walltime(now=NOW, gh_fn=gh, repos=["o/good"])
    assert data["runs_fetched"] == 2 and data["runs"] == 1
    text = "\n".join(review.render_ci_walltime(data))
    assert "read 2 of 2 reported by GitHub" in text
    assert "0 of 1 completed runs over 10 min" in text


def test_a_drained_window_prints_zero_runs_over_the_limit():
    data = {"runs": 40, "over_limit": 0, "limit_minutes": 10, "slowest": [], "unreadable": {}}
    assert "0 of 40 completed runs over 10 min" in "\n".join(review.render_ci_walltime(data))


def test_ci_walltime_rides_with_the_fleet_reads_only_in_production(monkeypatch):
    """Collected inside fleet_delivery_measures, so stubbing or disabling the fleet reads also
    stubs it; a replay that injects gh_fn gets no live CI reads unless it asks for them."""
    monkeypatch.setattr(review, "ci_walltime", lambda **_kw: {"runs": 0, "marker": True})

    def gh(_args, **_kw):
        return False, "", "unmeasured: replay"

    replay = review.fleet_delivery_measures(now=NOW, gh_fn=gh, opener_runner=lambda *a, **k: None)
    assert "ci_walltime" not in replay
    asked = review.fleet_delivery_measures(
        now=NOW, gh_fn=gh, opener_runner=lambda *a, **k: None, include_ci_walltime=True
    )
    assert asked["ci_walltime"]["marker"] is True
