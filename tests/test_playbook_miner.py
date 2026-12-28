"""playbook_miner: Gate 0 of the repo-playbook restart (owner decision 2026-12-12). No network."""

from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Event

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import playbook_miner as pm  # noqa: E402

DAY = 86400
NOW = 1_797_000_000
_REVIEW_TEXT = "You must run black with line-length 100 before pushing; ruff format is wrong here."


def _iso(ts: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _commit(ts, headline="work", login="github-actions[bot]", checks=None, oid="a" * 40):
    return {
        "commit": {
            "oid": oid,
            "committedDate": _iso(ts),
            "messageHeadline": headline,
            "author": {"name": login, "user": {"login": login}},
            "statusCheckRollup": {
                "contexts": {
                    "nodes": [{"name": n, "conclusion": c} for n, c in (checks or {}).items()]
                }
            },
        }
    }


def _pr(
    number,
    ts,
    *,
    head="cursor/issue-1",
    labels=(),
    commits=(),
    reviews=(),
    threads=(),
    review_ts=None,
    thread_ts=None,
):
    review_nodes = []
    for body in reviews:
        review_nodes.append(
            {
                "body": body,
                "submittedAt": _iso(review_ts if review_ts is not None else ts),
                "author": {"login": "r"},
            }
        )
    thread_nodes = []
    for body in threads:
        thread_nodes.append(
            {
                "comments": {
                    "nodes": [
                        {
                            "body": body,
                            "createdAt": _iso(thread_ts if thread_ts is not None else ts),
                            "author": {"login": "r"},
                        }
                    ]
                }
            }
        )
    return {
        "number": number,
        "createdAt": _iso(ts),
        "headRefName": head,
        "labels": {"nodes": [{"name": n} for n in labels]},
        "commits": {"nodes": list(commits)},
        "reviews": {"nodes": review_nodes},
        "reviewThreads": {"nodes": thread_nodes},
    }


def _rich_budget(remaining: int) -> dict:
    return {"rateLimit": {"remaining": remaining, "resetAt": "2026-12-12T18:00:00Z"}}


def _gh_payload(*, search=None, remaining=5000):
    data = _rich_budget(remaining)
    if search is not None:
        data["search"] = search
    return {"data": data}


class _Res:
    def __init__(self, payload=None, *, returncode=0, stdout="", stderr=""):
        if payload is not None:
            stdout = json.dumps(payload)
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


def _runner_from_plan(plan: list[dict]):
    state = {"i": 0}

    def runner(args, **kw):
        step = plan[state["i"]]
        state["i"] += 1
        return _Res(step)

    return runner, state


def setup_function():
    pm.reset_fleet_fetch_state()


def test_agent_prs_are_agent_branches_or_labels_never_sync():
    assert pm.is_agent_pr(_pr(1, NOW, head="codex/issue-9"))
    assert pm.is_agent_pr(_pr(1, NOW, head="fix/x", labels=["agent:gemini"]))
    assert not pm.is_agent_pr(_pr(1, NOW, head="fix/x"))
    assert not pm.is_agent_pr(_pr(1, NOW, head="sync/x", labels=["workflow:source-sync"]))


def test_ci_signature_needs_a_failure_repaired_later_on_the_same_pr():
    """Break demo: reduce the repair condition to `name in failed_at` and a check that failed and
    was then cancelled (never repaired) becomes an occurrence."""
    lint = "Python CI / lint-format"
    repaired = _pr(
        1,
        NOW,
        commits=[
            _commit(NOW, checks={lint: "FAILURE", "summary": "FAILURE"}),
            _commit(NOW + 60, checks={lint: "SUCCESS", "summary": "SUCCESS"}, oid="b" * 40),
        ],
    )
    sigs = {o["signature"]: o for o in pm.pr_occurrences("o/r", repaired)}
    assert set(sigs) == {f"ci:o/r:{lint}"}  # the aggregate `summary` is not a second failure
    assert sigs[f"ci:o/r:{lint}"]["klass"] == "convention"
    never_fixed = _pr(
        2,
        NOW,
        commits=[
            _commit(NOW, checks={lint: "FAILURE"}),
            _commit(NOW + 60, checks={lint: "CANCELLED"}, oid="c" * 40),
        ],
    )
    assert pm.pr_occurrences("o/r", never_fixed) == []


def test_autofix_commit_by_a_bot_is_an_occurrence_and_a_bootstrap_is_not():
    pr = _pr(
        1,
        NOW,
        commits=[
            _commit(NOW, "chore(cursor): bootstrap issue #1 autofix"),
            _commit(NOW + 5, "Cursor (autofix) automated update for PR #1"),
            _commit(NOW + 9, "autofix by hand", login="someone"),
        ],
    )
    occ = pm.pr_occurrences("o/r", pr)
    assert [o["signature"] for o in occ] == ["autofix:o/r"]
    assert "automated update" in occ[0]["evidence"]


def test_job_classes():
    assert pm.job_class("Python CI / lint-format") == "convention"
    assert pm.job_class("python ci / python 3.13") == "test"
    assert pm.job_class("Gate / gate") == "aggregate"
    assert pm.job_class("summary") == "aggregate"


def _autofix_pr(n, ts, repo_head="cursor/issue-1"):
    return _pr(n, ts, head=repo_head, commits=[_commit(ts, "Codex (autofix) automated update")])


def test_gate0_counts_only_independent_convention_signatures():
    """Pre-registered rule: >=5 convention signatures, each on >=3 agent PRs spanning >=3 days.
    Break demo: drop the span condition and the one-day burst repo counts, flipping FAIL to PASS."""
    prs = {}
    for k in range(5):
        repo = f"o/r{k}"
        if k < 4:
            prs[repo] = [_autofix_pr(i, NOW - 40 * DAY + i * 2 * DAY) for i in range(1, 4)]
        else:  # a one-day breakage burst: 3 PRs within hours
            prs[repo] = [_autofix_pr(i, NOW - 40 * DAY + i * 3600) for i in range(1, 4)]
        prs[repo].append(_pr(9, NOW - 5 * DAY))  # an agent PR without the signature
    result = pm.mine(prs, now=NOW, days=90, closer_path=Path("/nonexistent"))
    g = result["gate0"]
    assert g["counted"] == 4 and g["verdict"] == "FAIL"
    assert g["first_break"] == "no signature recurs on >=3 PRs over >=3 days" or g["counted"] < 5
    cand = next(c for c in result["candidates"] if c["repo"] == "o/r0")
    assert cand["counterexamples"] == {"count": 1, "sample": ["o/r0#9"]}
    assert cand["status"] == "candidate" and cand["expires_at"] == cand["last_seen"] + 60 * DAY
    assert cand["admissible_30d"] is False  # all three hits are 34-40 days old
    prs["o/r5"] = [_autofix_pr(i, NOW - 20 * DAY + i * 2 * DAY) for i in range(1, 4)]
    g = pm.mine(prs, now=NOW, days=90, closer_path=Path("/nonexistent"))["gate0"]
    assert (g["verdict"], g["counted"], g["admissible_30d"]) == ("PASS", 5, 1)
    assert g["first_break"] is None


def test_review_and_closer_texts_cluster_per_repo(tmp_path):
    prs = {
        "o/r": [
            _pr(i, NOW - 30 * DAY + i * 2 * DAY, threads=[_REVIEW_TEXT + f" (seen {i})"])
            for i in range(1, 4)
        ]
    }
    closer = tmp_path / "outcomes.jsonl"
    reason = (
        "Acceptance unmet: the verify floor in .verify-floor.json was not updated for new tests."
    )
    closer.write_text(
        "\n".join(
            json.dumps(
                {
                    "disposition": "followup",
                    "issue": f"o/r#{100 + i}",
                    "pr": i,
                    "rule": reason,
                    "ts": NOW - 30 * DAY + i * 2 * DAY,
                }
            )
            for i in range(1, 4)
        )
        + "\n"
        + json.dumps({"disposition": "met", "issue": "o/r#1", "pr": 1, "rule": reason, "ts": NOW})
    )
    result = pm.mine(prs, now=NOW, days=90, closer_path=closer)
    by_source = {c["source"]: c for c in result["candidates"]}
    assert by_source["review"]["prs"] == 3 and by_source["review"]["counted_for_gate0"]
    assert (
        by_source["closer"]["prs"] == 3 and "verify floor" in by_source["closer"]["candidate_text"]
    )


def test_review_recurrence_uses_review_event_timestamps_not_pr_creation(tmp_path):
    """PRs opened weeks apart can share a review comment the same day; span uses submittedAt."""
    created = [NOW - 40 * DAY, NOW - 35 * DAY, NOW - 30 * DAY]
    reviewed = NOW - 29 * DAY
    prs = {
        "o/r": [
            _pr(i, created[i - 1], threads=[_REVIEW_TEXT], thread_ts=reviewed) for i in range(1, 4)
        ]
    }
    cand = next(c for c in pm.mine(prs, now=NOW, days=90)["candidates"] if c["source"] == "review")
    assert cand["prs"] == 3
    assert cand["span_days"] == 0.0
    assert cand["counted_for_gate0"] is False
    assert cand["prs_last_30d"] == 3


def test_main_gate0_reads_a_written_file_and_names_an_absent_one(tmp_path, capsys):
    assert pm.main(["gate0", "--candidates", str(tmp_path / "none.json")]) == 2
    assert "no candidate file" in capsys.readouterr().out
    result = pm.mine({}, now=NOW, days=90, closer_path=Path("/nonexistent"))
    path = tmp_path / "c.json"
    path.write_text(json.dumps(result))
    assert pm.main(["gate0", "--candidates", str(path)]) == 1
    out = capsys.readouterr().out
    assert "Gate 0: FAIL" in out and "first break: no agent PRs read" in out


def test_fetch_pages_and_windows_through_the_runner():
    page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [{"number": 1}]}
    runner, state = _runner_from_plan(
        [
            _gh_payload(remaining=5000),
            _gh_payload(search=page, remaining=4900),
            _gh_payload(search=page, remaining=4800),
        ]
    )
    calls = []
    real = runner

    def counting(args, **kw):
        calls.append(args)
        return real(args, **kw)

    prs = pm.fetch_repo_prs("o/r", NOW - 15 * DAY, NOW, window_days=10, runner=counting)
    assert len(calls) == 3 and len(prs) == 2  # primary read + one page per window


def test_fetch_all_600_check_contexts_for_manager_database_pr_1686(tmp_path):
    """Model the reported 2811d4abe694 rollup with qualifying checks on its last page."""
    repo = "stranske/Manager-Database"
    lint_checks = {f"lint shard {i}": "FAILURE" for i in range(5)}
    passing_checks = dict.fromkeys(lint_checks, "SUCCESS")
    failing = _commit(
        NOW - 6 * DAY,
        oid="2811d4abe694735b7235f61c56623f579a8962b5",
        checks={
            **dict.fromkeys((f"build shard {i}" for i in range(595)), "SUCCESS"),
            **lint_checks,
        },
    )
    commit = failing["commit"]
    commit["id"] = "commit-2811d4abe694"
    contexts = commit["statusCheckRollup"]["contexts"]
    all_checks = contexts["nodes"]

    def context_page(offset):
        end = offset + 60
        return {
            "nodes": all_checks[offset:end],
            "totalCount": 600,
            "pageInfo": {"hasNextPage": end < 600, "endCursor": f"context-{end}"},
        }

    contexts.update(context_page(0))
    prs = [
        _pr(
            1686,
            NOW - 6 * DAY,
            commits=[failing, _commit(NOW - 6 * DAY + 1, checks=passing_checks)],
        ),
        *[
            _pr(
                number,
                ts,
                commits=[_commit(ts, checks=lint_checks), _commit(ts + 1, checks=passing_checks)],
            )
            for number, ts in [(1687, NOW - 4 * DAY), (1688, NOW - DAY)]
        ],
    ]
    # The short rollups are complete in the search response.
    for pr in prs:
        for entry in pr["commits"]["nodes"]:
            connection = entry["commit"]["statusCheckRollup"]["contexts"]
            connection.setdefault("pageInfo", {"hasNextPage": False, "endCursor": None})
            connection.setdefault("totalCount", len(connection["nodes"]))
    cursors = []

    def runner(args, **kw):
        fields = dict(args[i + 1].split("=", 1) for i, arg in enumerate(args) if arg == "-F")
        if "q" in fields:
            return _Res(_gh_payload(search={"pageInfo": {"hasNextPage": False}, "nodes": prs}))
        if "id" in fields:
            assert fields["id"] == commit["id"]
            cursor = fields["after"]
            cursors.append(cursor)
            return _Res(
                {
                    "data": {
                        **_rich_budget(4900),
                        "node": {
                            "oid": commit["oid"],
                            "statusCheckRollup": {
                                "contexts": context_page(int(cursor.removeprefix("context-")))
                            },
                        },
                    }
                }
            )
        return _Res(_gh_payload())

    fetched = pm.fetch_repo_prs(repo, NOW - 7 * DAY, NOW, runner=runner, cache=tmp_path)
    fetched_commit = fetched[0]["commits"]["nodes"][0]["commit"]
    retrieved = fetched_commit["statusCheckRollup"]["contexts"]["nodes"]
    assert len(retrieved) == 600, f"retrieved {len(retrieved)} of 600 check contexts"
    assert retrieved == all_checks
    assert cursors == [f"context-{n}" for n in range(60, 600, 60)]
    assert pm.fetch_repo_prs(repo, NOW - 7 * DAY, NOW, cache=tmp_path, offline=True) == fetched
    result = pm.mine({repo: fetched}, now=NOW, days=7, closer_path=tmp_path / "missing.jsonl")
    assert result["gate0"]["verdict"] == "PASS"
    assert result["gate0"]["counted"] == 5
    assert all(candidate["counterexamples"]["count"] == 0 for candidate in result["candidates"])


def test_fetch_rejects_a_cached_check_rollup_with_missing_contexts(tmp_path):
    commit = _commit(NOW - DAY, checks={"lint": "SUCCESS"})
    commit["commit"]["statusCheckRollup"]["contexts"].update(
        totalCount=600, pageInfo={"hasNextPage": False, "endCursor": "context-600"}
    )
    kept = tmp_path / f"o__r.{NOW - 2 * DAY}-{NOW}.json"
    kept.write_text(json.dumps([_pr(1, NOW - DAY, commits=[commit])]))

    with pytest.raises(pm.NotCached, match="incomplete cached check contexts"):
        pm.fetch_repo_prs("o/r", NOW - 2 * DAY, NOW, cache=tmp_path, offline=True)


def test_unfinished_check_contexts_leave_the_repo_unread_at_the_budget_floor(tmp_path, monkeypatch):
    commit = _commit(NOW - DAY, checks={"lint": "FAILURE"})
    commit["commit"]["id"] = "commit-a"
    commit["commit"]["statusCheckRollup"]["contexts"].update(
        totalCount=600, pageInfo={"hasNextPage": True, "endCursor": "context-60"}
    )
    page = {
        "pageInfo": {"hasNextPage": False},
        "nodes": [_pr(1, NOW - DAY, commits=[commit])],
    }
    runner, state = _runner_from_plan(
        [_gh_payload(), _gh_payload(search=page, remaining=pm.BUDGET_FLOOR)]
    )
    monkeypatch.setattr(pm, "fleet_repos", lambda: ["o/r"])
    cache = tmp_path / "cache"

    result = pm.run(days=2, out=tmp_path / "out.json", cache=cache, now=NOW, runner=runner)

    assert result["gate0"]["verdict"] == "INCOMPLETE"
    assert result["meta"]["errors"]["o/r"].startswith("BudgetStop:")
    assert state["i"] == 2
    assert not list(cache.glob("*.json"))


def test_short_terminal_check_context_page_leaves_the_repo_unread(tmp_path, monkeypatch):
    checks = dict.fromkeys((f"lint shard {i}" for i in range(60)), "FAILURE")
    commit = _commit(NOW - DAY, checks=checks)
    commit["commit"]["id"] = "commit-a"
    commit["commit"]["statusCheckRollup"]["contexts"].update(
        totalCount=600, pageInfo={"hasNextPage": True, "endCursor": "context-60"}
    )
    page = {
        "pageInfo": {"hasNextPage": False},
        "nodes": [_pr(1, NOW - DAY, commits=[commit])],
    }
    continuation = {
        "data": {
            **_rich_budget(4900),
            "node": {
                "oid": commit["commit"]["oid"],
                "statusCheckRollup": {
                    "contexts": {
                        "totalCount": 600,
                        "nodes": [{"name": "final lint shard", "conclusion": "FAILURE"}],
                        "pageInfo": {"hasNextPage": False, "endCursor": "context-61"},
                    }
                },
            },
        }
    }
    runner, state = _runner_from_plan([_gh_payload(), _gh_payload(search=page), continuation])
    monkeypatch.setattr(pm, "fleet_repos", lambda: ["o/r"])
    cache = tmp_path / "cache"

    result = pm.run(days=2, out=tmp_path / "out.json", cache=cache, now=NOW, runner=runner)

    assert result["gate0"]["verdict"] == "INCOMPLETE"
    assert "retrieved 61 of 600 check contexts" in result["meta"]["errors"]["o/r"]
    assert state["i"] == 3
    assert not list(cache.glob("*.json"))


def test_fetch_refreshes_a_full_legacy_check_context_page(tmp_path):
    checks = dict.fromkeys((f"lint shard {i}" for i in range(60)), "SUCCESS")
    commit = _commit(NOW - DAY, checks=checks)
    pr = _pr(1, NOW - DAY, commits=[commit])
    kept = tmp_path / f"o__r.{NOW - 2 * DAY}-{NOW}.json"
    kept.write_text(json.dumps([pr]))

    with pytest.raises(pm.NotCached, match="incomplete cached check contexts"):
        pm.fetch_repo_prs("o/r", NOW - 2 * DAY, NOW, cache=tmp_path, offline=True)

    commit["commit"]["statusCheckRollup"]["contexts"].update(
        totalCount=60, pageInfo={"hasNextPage": False, "endCursor": "context-60"}
    )
    page = {"pageInfo": {"hasNextPage": False}, "nodes": [pr]}
    runner, state = _runner_from_plan([_gh_payload(), _gh_payload(search=page)])
    assert pm.fetch_repo_prs("o/r", NOW - 2 * DAY, NOW, runner=runner, cache=tmp_path) == [pr]
    assert state["i"] == 2
    assert pm.fetch_repo_prs("o/r", NOW - 2 * DAY, NOW, cache=tmp_path, offline=True) == [pr]


def test_a_partial_read_never_prints_fail_and_a_pass_on_it_stands():
    """Signatures are per repo, so an unread repo can only add. Break demo: drop the INCOMPLETE
    branch in gate0_reading and an unread fleet reads FAIL, the measured-zero word."""
    meta = {"agent_prs": 10, "prs_read": 10, "repos": 1, "days": 90, "errors": {"o/x": "504"}}
    g = pm.gate0_reading([], meta)
    assert g["verdict"] == "INCOMPLETE" and "1 repos unread" in g["first_break"]
    counted = [{"counted_for_gate0": True, "source": "ci", "repo": f"o/r{i}"} for i in range(5)]
    assert pm.gate0_reading(counted, meta)["verdict"] == "PASS"


def test_fetch_backs_off_on_the_secondary_rate_limit_and_resumes_from_its_cache(tmp_path):
    slept = []
    page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [{"number": 7}]}
    state = {"calls": 0}

    def runner(args, **kw):
        state["calls"] += 1
        if state["calls"] == 1:
            return _Res(returncode=1, stdout="", stderr="You have exceeded a secondary rate limit.")
        if state["calls"] == 2:
            return _Res(_gh_payload(remaining=5000))
        return _Res(_gh_payload(search=page, remaining=4800))

    prs = pm.fetch_repo_prs(
        "o/r", NOW - 5 * DAY, NOW, runner=runner, cache=tmp_path, sleep=slept.append
    )
    assert prs == [{"number": 7}] and slept == [60]
    calls = state["calls"]
    again = pm.fetch_repo_prs("o/r", NOW - 5 * DAY, NOW, runner=runner, cache=tmp_path)
    assert again == prs and state["calls"] == calls  # the finished window came from the cache


def test_mined_block_carries_counted_unexpired_rules_for_the_targets_repo_only(tmp_path):
    def cand(repo, sig, counted=True, expires=NOW + DAY, prs=3, source="autofix"):
        return {
            "repo": repo,
            "source": source,
            "signature": sig,
            "counted_for_gate0": counted,
            "expires_at": expires,
            "prs": prs,
            "candidate_text": f"rule for {sig}",
        }

    path = tmp_path / "c.json"
    path.write_text(
        json.dumps(
            {
                "candidates": [
                    cand("o/r", "a", prs=4),
                    cand("o/r", "b", counted=False),
                    cand("o/r", "c", expires=NOW - 1),
                    cand("o/r", "r", source="review"),
                    cand("o/other", "d"),
                ]
            }
        )
    )
    block = pm.mined_block({"target": "o/r#5"}, path=path, now=NOW)
    assert block.startswith("MINED REPO RULES (o/r)") and "rule for a" in block
    assert "rule for b" not in block and "rule for c" not in block and "rule for d" not in block
    assert "rule for r" not in block
    assert pm.mined_block({"target": "x/y#1"}, path=path, now=NOW) is None
    assert pm.mined_block({"target": "o/r#5"}, path=tmp_path / "absent.json", now=NOW) is None


def test_fetch_stops_before_the_first_heavy_page_when_starting_budget_is_low(tmp_path):
    """Break demo: drop the primary read and the second repo spends on a heavy page."""
    page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [{"number": 1}]}
    calls: list[list[str]] = []

    def runner(args, **kw):
        calls.append(args)
        if any("search" in a for a in args if a.startswith("query=")):
            return _Res(_gh_payload(search=page, remaining=pm.BUDGET_FLOOR))
        return _Res(_gh_payload(remaining=pm.BUDGET_FLOOR + pm.PAGE_COST_ALLOWANCE))

    try:
        pm.fetch_repo_prs("o/r", NOW - 5 * DAY, NOW, runner=runner, cache=tmp_path)
    except pm.BudgetStop:
        pass
    else:
        raise AssertionError("expected BudgetStop on low starting budget")
    assert not any("search" in a for args in calls for a in args if a.startswith("query="))


def test_run_propagates_budget_stop_across_repos(tmp_path, monkeypatch):
    page = {"pageInfo": {"hasNextPage": False}, "nodes": [_pr(1, NOW - DAY)]}
    runner, state = _runner_from_plan(
        [_gh_payload(remaining=5000), _gh_payload(search=page, remaining=pm.BUDGET_FLOOR)]
    )
    (tmp_path / f"o__b.{NOW - 5 * DAY}-{NOW}.json").write_text(json.dumps([_pr(2, NOW - DAY)]))
    monkeypatch.setattr(pm, "fleet_repos", lambda: ["o/a", "o/b", "o/c"])
    result = pm.run(days=5, out=tmp_path / "out.json", cache=tmp_path, now=NOW, runner=runner)
    assert result["meta"]["repos"] == result["meta"]["prs_read"] == result["meta"]["agent_prs"] == 2
    assert list(result["meta"]["errors"]) == ["o/c"]
    assert result["meta"]["errors"]["o/c"].startswith("BudgetStop:")
    assert state["i"] == 2  # one initial budget read and one heavy page


def test_workers_share_the_budget_before_releasing_the_heavy_request_lock(monkeypatch):
    page = {"pageInfo": {"hasNextPage": False}, "nodes": [{"number": 1}]}
    first_response = Event()
    first_released_lock = Event()
    second_finished = Event()
    heavy_requests = []
    lock = pm._GRAPHQL_LOCK

    def runner(args, **kw):
        query = next((arg for arg in args if arg.startswith("q=repo:")), None)
        if query is None:
            return _Res(_gh_payload(remaining=5000))
        heavy_requests.append(query)
        if query.startswith("q=repo:o/a "):
            first_response.set()
        return _Res(_gh_payload(search=page, remaining=pm.BUDGET_FLOOR))

    class InterleavedLock:
        def __enter__(self):
            lock.acquire()

        def __exit__(self, *exc):
            pause_first = first_response.is_set() and not first_released_lock.is_set()
            if pause_first:
                first_released_lock.set()
            lock.release()
            # Let worker two run before worker one can enter another critical section.
            if pause_first:
                assert second_finished.wait(5)

    monkeypatch.setattr(pm, "_GRAPHQL_LOCK", InterleavedLock())
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(pm.fetch_repo_prs, "o/a", NOW - DAY, NOW, runner=runner)
        try:
            assert first_released_lock.wait(5)
            second = pool.submit(pm.fetch_repo_prs, "o/b", NOW - DAY, NOW, runner=runner)
            with pytest.raises(pm.BudgetStop):
                second.result(timeout=5)
            assert len(heavy_requests) == 1
        finally:
            second_finished.set()
        assert first.result(timeout=5) == page["nodes"]


def test_fetch_caches_a_complete_final_page_that_lands_at_the_floor(tmp_path):
    """A finished window is kept even when the page that completes it hits the floor."""
    page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [{"number": 3}]}
    runner, _ = _runner_from_plan(
        [_gh_payload(remaining=5000), _gh_payload(search=page, remaining=pm.BUDGET_FLOOR)]
    )
    assert pm.fetch_repo_prs("o/r", NOW - 5 * DAY, NOW, runner=runner, cache=tmp_path) == [
        {"number": 3}
    ]
    cached = list(tmp_path.glob("o__r.*.json"))
    assert len(cached) == 1 and json.loads(cached[0].read_text()) == [{"number": 3}]
    assert pm.fetch_repo_prs("o/r", NOW - 5 * DAY, NOW, runner=runner, cache=tmp_path) == [
        {"number": 3}
    ]


def test_fetch_stops_at_the_shared_budget_floor_and_offline_names_an_uncached_window(tmp_path):
    """2026-12-12: a full read drained the fleet's GraphQL budget. Break demo: drop the floor check
    and the second window is fetched although the budget is at the floor."""
    page = {"pageInfo": {"hasNextPage": False}, "nodes": [{"number": 1}]}
    runner, _ = _runner_from_plan(
        [_gh_payload(remaining=5000), _gh_payload(search=page, remaining=pm.BUDGET_FLOOR)]
    )
    try:
        pm.fetch_repo_prs("o/r", NOW - 15 * DAY, NOW, window_days=10, runner=runner, cache=tmp_path)
    except pm.BudgetStop as exc:
        assert "floor" in str(exc)
    else:
        raise AssertionError("no BudgetStop at the floor")
    assert list(tmp_path.glob("*.json"))  # the complete first window was cached
    try:
        pm.fetch_repo_prs(
            "o/r", NOW - 15 * DAY, NOW, window_days=10, runner=runner, cache=tmp_path, offline=True
        )
    except pm.NotCached:
        pass
    else:
        raise AssertionError("an uncached window was read as empty")
    # first window served from cache; offline still names the second window unread


def test_review_text_without_event_time_falls_back_to_the_pr_time():
    """Windows cached before the event-time fields were fetched must still yield review texts."""
    ts = 1_790_000_000
    pr = {
        "createdAt": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reviews": {"nodes": [{"body": "use the repo formatter", "author": {"login": "r"}}]},
        "reviewThreads": {
            "nodes": [{"comments": {"nodes": [{"body": "rename this", "author": {"login": "r"}}]}}]
        },
    }
    texts = pm.review_texts(pr)
    assert [t[2] for t in texts] == [ts, ts]


def test_a_504_heavy_page_switches_the_repo_to_list_then_detail_for_agent_prs_only(monkeypatch):
    """2026-12-12: Workflows, Orchestrator, Ready and trip-planner answered every heavy page with
    HTTP 504. The light path lists PRs, then fetches each AGENT PR alone, and mines the same."""
    monkeypatch.setattr(pm, "RETRIES", 1)
    agent = _pr(7, NOW - DAY, commits=[_commit(NOW - DAY, "chore: autofix formatting")])
    contexts = agent["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]
    contexts.update(totalCount=0, pageInfo={"hasNextPage": False, "endCursor": None})
    listed = {
        "pageInfo": {"hasNextPage": False, "endCursor": None},
        "nodes": [
            {
                "number": 7,
                "createdAt": agent["createdAt"],
                "headRefName": "cursor/issue-1",
                "labels": {"nodes": []},
            },
            {
                "number": 8,
                "createdAt": agent["createdAt"],
                "headRefName": "feature/x",
                "labels": {"nodes": []},
            },
        ],
    }
    seen: list[str] = []

    def runner(args, **kw):
        query = next(a for a in args if a.startswith("query="))
        if "rateLimit{cost remaining resetAt}}" in query and "search" not in query:
            return _Res(_gh_payload(remaining=5000))
        if "first:5" in query:
            seen.append("heavy")
            return _Res(returncode=1, stderr="gh: HTTP 504")
        if "first:25" in query:
            seen.append("list")
            return _Res(_gh_payload(search=listed))
        seen.append("detail:" + next(a for a in args if a.startswith("number=")))
        data = _rich_budget(4990)
        data["repository"] = {"pullRequest": agent}
        return _Res({"data": data})

    prs = pm.fetch_repo_prs(
        "o/r", NOW - 15 * DAY, NOW, window_days=10, runner=runner, sleep=lambda s: None
    )
    # First window: heavy fails, then light; the second window goes light directly.
    assert seen == ["heavy", "list", "detail:number=7", "list", "detail:number=7"]
    assert [p["number"] for p in prs] == [7, 8, 7, 8]
    assert [o["signature"] for o in pm.pr_occurrences("o/r", prs[0])] == ["autofix:o/r"]
    # A failure that is not a timeout is not hidden behind the light path.
    with pytest.raises(RuntimeError, match="HTTP 502"):
        pm.fetch_repo_prs(
            "o/r",
            NOW - DAY,
            NOW,
            runner=lambda a, **k: (
                _Res(returncode=1, stderr="gh: HTTP 502")
                if "first:5" in next(x for x in a if x.startswith("query="))
                else _Res(_gh_payload(remaining=5000))
            ),
            sleep=lambda s: None,
        )


def test_the_detail_path_pages_commits_and_stops_at_the_heavy_paths_hundred(monkeypatch):
    """Workflows#3712 (95 commits x ~100 contexts) timed out as one detail request, 2026-12-12.
    Commits come DETAIL_COMMIT_PAGE to a request and continue to the heavy path's 100, no further.
    """
    monkeypatch.setattr(pm, "RETRIES", 1)
    page = pm.DETAIL_COMMIT_PAGE
    total = 130

    def commit(i):
        headline = "chore: autofix formatting" if i == 99 else f"c{i}"
        node = _commit(NOW - DAY + i, headline, oid=f"{i:040d}")
        node["commit"]["statusCheckRollup"]["contexts"].update(
            totalCount=0, pageInfo={"hasNextPage": False, "endCursor": None}
        )
        return node

    def chunk(start):
        nodes = [commit(i) for i in range(start, min(start + page, total))]
        more = start + page < total
        return {"pageInfo": {"hasNextPage": more, "endCursor": f"c{start + page}"}, "nodes": nodes}

    pr = _pr(7, NOW - DAY, commits=[])
    pr["commits"] = chunk(0)
    calls: list[str] = []

    def runner(args, **kw):
        query = next(a for a in args if a.startswith("query="))
        if "rateLimit{cost remaining resetAt}}" in query and "repository" not in query:
            return _Res(_gh_payload(remaining=5000))
        assert f"commits(first:{page}" in query
        after = next((a for a in args if a.startswith("after=")), None)
        calls.append(after or "first")
        data = _rich_budget(4990)
        start = int(after.split("=c")[1]) if after else 0
        data["repository"] = {"pullRequest": {"commits": chunk(start)}}
        return _Res({"data": data})

    pm._complete_commits(pr, "o", "r", runner, lambda s: None)
    nodes = pr["commits"]["nodes"]
    assert len(nodes) == pm.DETAIL_COMMIT_LIMIT == 100
    assert calls == [f"after=c{n}" for n in range(page, 100, page)]
    assert nodes[99]["commit"]["messageHeadline"] == "chore: autofix formatting"
    assert len({n["commit"]["oid"] for n in nodes}) == 100


def test_a_control_group_at_the_ceiling_ends_the_test_and_keeps_the_rules(tmp_path, monkeypatch):
    import sqlite3

    read_now = pm.PBM_P1["epoch"] + 2 * DAY
    admit_path = tmp_path / "admitted.json"
    admit_path.write_text(
        json.dumps(
            {
                "candidates": [
                    {
                        "repo": "o/r",
                        "rule_id": "pbm-a",
                        "source": "autofix",
                        "signature": "autofix:o/r",
                        "counted_for_gate0": True,
                        "admissible_30d": True,
                        "expires_at": read_now + DAY,
                        "prs": 4,
                        "candidate_text": "Run black with line-length 100 before pushing changes.",
                    }
                ]
            }
        )
    )
    monkeypatch.setattr(pm, "ADMIT_FROM", str(admit_path))

    con = sqlite3.connect(":memory:")
    con.execute(
        "CREATE TABLE runs (run_id TEXT, ts INTEGER, target TEXT, mode TEXT, source TEXT, "
        "routing_metadata TEXT)"
    )
    con.execute("CREATE TABLE run_pushes (run_id TEXT, branches_json TEXT)")

    arm_by_sha: dict[str, str] = {}
    clean_by_sha: dict[str, bool] = {}
    idx = 0
    for h in range(23):
        # Interleave invoke targets earlier than later hold targets to verify control-first order.
        if h < 10:
            inv_sha = f"{idx:040d}"
            arm_by_sha[inv_sha] = "invoke"
            clean_by_sha[inv_sha] = True
            con.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?)",
                (
                    f"r{idx}",
                    pm.PBM_P1["epoch"] + idx,
                    f"o/r#inv-{h}",
                    "local",
                    "orchestrator_local",
                    json.dumps(
                        {
                            "repo_playbook": {
                                "injected": True,
                                "held": False,
                                "mined": {"arm": "invoke", "rules": ["pbm-a"]},
                            }
                        }
                    ),
                ),
            )
            con.execute(
                "INSERT INTO run_pushes VALUES (?,?)",
                (
                    f"r{idx}",
                    json.dumps(
                        [
                            {
                                "branch": "b",
                                "pushed_ts": pm.PBM_P1["epoch"] + idx + 60,
                                "sha": inv_sha,
                            }
                        ]
                    ),
                ),
            )
            idx += 1

        hold_sha = f"{idx:040d}"
        arm_by_sha[hold_sha] = "hold"
        clean_by_sha[hold_sha] = h != 5  # 19 of first 20 control targets clean, 1 dirty
        con.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?,?)",
            (
                f"r{idx}",
                pm.PBM_P1["epoch"] + idx,
                f"o/r#hold-{h}",
                "local",
                "orchestrator_local",
                json.dumps(
                    {
                        "repo_playbook": {
                            "injected": True,
                            "held": False,
                            "mined": {"arm": "hold", "rules": ["pbm-a"]},
                        }
                    }
                ),
            ),
        )
        con.execute(
            "INSERT INTO run_pushes VALUES (?,?)",
            (
                f"r{idx}",
                json.dumps(
                    [{"branch": "b", "pushed_ts": pm.PBM_P1["epoch"] + idx + 60, "sha": hold_sha}]
                ),
            ),
        )
        idx += 1

    seen_shas: list[str] = []

    def fake_score(repo, sha, runner=None):
        seen_shas.append(sha)
        return {"clean": clean_by_sha[sha]}

    monkeypatch.setattr(pm, "score_push", fake_score)

    reading = pm.production_read(now=read_now, con=con)
    frozen = reading["frozen"]
    assert isinstance(frozen, dict)
    assert frozen["verdict"] == "cannot decide"
    assert frozen["hold"] == [19, 20]
    assert len(seen_shas) == 20
    assert all(arm_by_sha[sha] == "hold" for sha in seen_shas)
    assert len(pm.admitted_rules("o/r", now=read_now)) == 1

    line = pm.format_production_read(reading)
    assert "cannot decide" in line
    assert "withdrawn" not in line

    # A subsequent read returns the stored verdict without touching GitHub or the database.
    def fail_score(*a, **k):
        raise AssertionError("score_push must not be called once a verdict is stored")

    monkeypatch.setattr(pm, "score_push", fail_score)
    again = pm.production_read(now=read_now + DAY, con=None)
    assert again["frozen"] == frozen
