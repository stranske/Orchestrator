"""Actual transport metadata must not change a command's known disposition."""

import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import github_api_observer as observer
import switch_review


def test_shared_reader_observes_requests_without_replaying_or_leaking(tmp_path, monkeypatch):
    assert Path(os.environ["LANE_API_EVENTS"]).parent == tmp_path
    events = tmp_path / "events.jsonl"
    monkeypatch.setenv("LANE_API_EVENTS", str(events))
    monkeypatch.delenv("ORCH_API_LANE", raising=False)
    secret = "ghp_" + "privatecredential" * 3
    trace = (
        "> GET /rate_limit?private=query HTTP/1.1\n"
        f"> Authorization: token {secret}\nprivate body\n"
        "< HTTP/2.0 503 Service Unavailable\n"
        "< X-Ratelimit-Resource: core\n< X-Ratelimit-Remaining: 4010\n"
        "> GET /rate_limit HTTP/1.1\n< HTTP/2.0 200 OK\n"
        "< X-Ratelimit-Resource: core\n< X-Ratelimit-Remaining: 4009\n"
    )
    calls = []

    def completed(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, '{"resources":{}}', trace)

    with monkeypatch.context() as patch:
        patch.setattr(observer.subprocess, "run", completed)
        assert switch_review._gh_call(["api", "rate_limit"]) == (True, '{"resources":{}}', "")
    rows = [json.loads(line) for line in events.read_text().splitlines()]
    assert len(calls) == 1 and calls[0][1]["env"]["GH_DEBUG"] == "api"
    assert [(r["http_status"], r["remaining"]) for r in rows] == [(503, 4010), (200, 4009)]
    assert all(r["lane"] == "other" and r["component"] == "shared-gh-reader" for r in rows)
    assert all(r["callsite"]["file"] == "test_github_api_observer.py" for r in rows)
    assert secret not in events.read_text() and "private" not in events.read_text()

    with monkeypatch.context() as patch:
        patch.setenv("LANE_API_EVENTS", str(tmp_path / "query.jsonl"))
        patch.setattr(
            observer.subprocess,
            "run",
            lambda args, **kwargs: subprocess.CompletedProcess(
                args,
                0,
                '{"data":{"rateLimit":{"cost":7}}}',
                "> POST /graphql HTTP/1.1\n< HTTP/2.0 200 OK\n< X-Ratelimit-Resource: graphql\n",
            ),
        )
        assert switch_review._gh_call(["api", "graphql"])[0]
    query = json.loads((tmp_path / "query.jsonl").read_text())
    assert query["graphql_cost"] == 7 and query["resource"] == "graphql"

    with monkeypatch.context() as patch:
        patch.setenv("LANE_API_EVENTS", str(tmp_path / "private-query.jsonl"))
        patch.setattr(observer.subprocess, "run", completed)
        assert switch_review._gh_call(["api", "/rate_limit?credential=" + secret])[0]
    private_query = (tmp_path / "private-query.jsonl").read_text()
    assert secret not in private_query and "credential=" not in private_query
    assert (
        observer.operation_name(
            ["api", "https://user:password@api.github.com/rate_limit?credential=" + secret]
        )
        == "api https://api.github.com/rate_limit"
    )

    # Even a truncated trace without header markers must never escape as an error reason.
    with monkeypatch.context() as patch:
        patch.setenv("LANE_API_EVENTS", str(tmp_path / "ordinary-error.jsonl"))
        patch.setenv("ORCH_API_LANE", "closer")
        patch.setattr(
            observer.subprocess,
            "run",
            lambda args, **kwargs: subprocess.CompletedProcess(
                args, 1, "", "private response body\nBearer privatecredential\ngh: HTTP 403\n"
            ),
        )
        ok, output, reason = switch_review._gh_call(["api", "rate_limit"])
        assert not ok and output == "" and "HTTP 403" in reason
        assert "private" not in reason and "Bearer" not in reason
    ordinary = json.loads((tmp_path / "ordinary-error.jsonl").read_text())
    assert ordinary["lane"] == "closer" and ordinary["coverage"] == "unknown"

    # A recording failure cannot turn a confirmed operation into a retry.
    with monkeypatch.context() as patch:
        patch.setenv("LANE_API_EVENTS", str(tmp_path))
        patch.setattr(observer.subprocess, "run", completed)
        before = len(calls)
        assert switch_review._gh_call(["api", "rate_limit"])[0]
        assert len(calls) == before + 1

    timeout = subprocess.TimeoutExpired("gh", 1, output=b"partial", stderr=trace.encode())

    def timed_out(*args, **kwargs):
        raise timeout

    with monkeypatch.context() as patch:
        patch.setenv("LANE_API_EVENTS", str(tmp_path / "timeout.jsonl"))
        patch.setattr(observer.subprocess, "run", timed_out)
        ok, output, reason = switch_review._gh_call(["api", "graphql", "-f", "query=" + secret])
        assert not ok and output == "" and "timed out" in reason
        assert secret not in reason
        assert secret not in timeout.stderr
        timeout = subprocess.TimeoutExpired("gh", 1, output=b"partial", stderr=trace.encode())
        ok, output, reason = switch_review._gh_call(["api", "/rate_limit?credential=" + secret])
        assert not ok and output == "" and "timed out" in reason
        assert secret not in reason and "credential=" not in reason
    assert secret not in timeout.stderr
    timed_rows = [
        json.loads(line) for line in (tmp_path / "timeout.jsonl").read_text().splitlines()
    ]
    assert all(r["coverage"] == "partial" for r in timed_rows)


def test_map_in_order_aborts_without_scanning_the_rest_of_the_fleet():
    calls: list[str] = []

    def read_repo(repo: str) -> str | None:
        calls.append(repo)
        time.sleep(0.05)
        return None if repo == repos[0] else repo

    repos = [f"org/repo{i}" for i in range(17)]
    assert observer.map_in_order(read_repo, repos, abort_if=lambda row: row is None) == [None]
    assert len(calls) < len(repos), calls


def test_map_in_order_abort_after_success_issues_exactly_two_reads():
    repos = [f"org/repo{i}" for i in range(17)]
    calls: list[str] = []

    def read_repo(repo: str) -> str | None:
        calls.append(repo)
        time.sleep(0.05)
        if repo == repos[0]:
            return "ok"
        return None

    assert observer.map_in_order(read_repo, repos, abort_if=lambda row: row is None) == [
        "ok",
        None,
    ]
    assert calls == repos[:2]


def test_map_in_order_caps_concurrent_reads_across_callers():
    active = 0
    peak = 0
    lock = threading.Lock()

    def read(item: int) -> int:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.12)
        with lock:
            active -= 1
        return item

    with ThreadPoolExecutor(max_workers=3) as outer:
        futures = [
            outer.submit(observer.map_in_order, read, [base, base + 10, base + 20])
            for base in range(3)
        ]
        for future in futures:
            future.result()
    assert peak <= observer.PARALLEL_READS
