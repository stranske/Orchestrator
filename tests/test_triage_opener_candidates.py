"""The opener's unverdicted candidates join the hourly triage cycle (2026-12-09).

Added to the priority search, never replacing it; bounded by OPENER_EXTRA_CAP; keyed on the same
lowercased `owner/repo#N` the opener:start hook joins on; read from the opener's own rounds log.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import backlog
import triage_shadow as ts

NOW = 2_000_000_000.0


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rounds(path, *rounds: tuple[float, list[tuple[str, str]]]) -> None:
    path.write_text(
        "\n".join(
            json.dumps({"ts": _iso(t), "items": [{"target": tg, "action": a} for tg, a in items]})
            for t, items in rounds
        )
        + "\n"
    )


def _corpus(path, verdicts: dict[str, str], at: float) -> None:
    path.write_text(
        json.dumps(
            {
                "ts": int(at * 1e9),
                "triage_valid": True,
                "live_proposal": True,
                "recommendations": [{"target": t, "action": a} for t, a in verdicts.items()],
            }
        )
        + "\n"
    )


@pytest.fixture
def files(tmp_path):
    rounds, corpus = tmp_path / "rounds.jsonl", tmp_path / "triage-shadow.jsonl"
    corpus.write_text("")
    return rounds, corpus


def test_only_unverdicted_open_candidates_not_already_searched_are_added(files):
    rounds, corpus = files
    _rounds(
        rounds,
        (NOW - 3 * 3600, [("o/r#9", "deferred")]),  # older than the lookback
        (
            NOW - 3000,
            [
                ("o/r#1", "deferred"),
                ("o/r#2", "no-capacity"),  # verdict fresh in the corpus
                ("o/r#3", "deferred"),  # later pr-linked: the opener will not start it
                ("o/r#4", "already-parked"),
                ("O/R#5", "judge-failed"),  # already brought by the priority search
                ("o/r#6", "start"),  # started: a verdict now would come after the start
            ],
        ),
        (NOW - 600, [("o/r#3", "pr-linked"), ("o/r#7", "format-unfixed")]),
    )
    _corpus(corpus, {"o/r#2": "work_now"}, NOW - 3600)
    got = ts.opener_unverdicted_targets({"o/r#5"}, now=NOW, rounds=rounds, corpus=corpus)
    assert got["selected"] == ["o/r#1", "o/r#7"]  # oldest first seen first
    assert got["held_by_cap"] == 0
    assert got["considered"] == 7


def test_the_cap_bounds_one_call_and_counts_what_it_held_back(files):
    rounds, corpus = files
    burst = [(f"o/r#{n}", "deferred") for n in range(1, ts.OPENER_EXTRA_CAP + 6)]
    _rounds(rounds, (NOW - 60, burst))
    got = ts.opener_unverdicted_targets(set(), now=NOW, rounds=rounds, corpus=corpus)
    assert len(got["selected"]) == ts.OPENER_EXTRA_CAP == 10
    assert got["held_by_cap"] == 5
    assert (
        ts.opener_unverdicted_targets(set(), now=NOW, rounds=rounds, corpus=corpus, cap=0)[
            "selected"
        ]
        == []
    )


def test_no_candidates_is_an_empty_list_not_an_error(files):
    rounds, corpus = files
    _rounds(rounds, (NOW - 60, [("o/r#1", "already-pr_linked")]))
    got = ts.opener_unverdicted_targets(set(), now=NOW, rounds=rounds, corpus=corpus)
    assert got == {"selected": [], "held_by_cap": 0, "considered": 1}


def _fake_gh(search: list[dict], issues: dict[str, dict], calls: list, fail: set | None = None):
    """`fail` holds ("pr", repo) or ("graphql", "owner/repo#n") reads that return an error."""
    fail = fail or set()

    def run(argv, **kw):
        calls.append(argv)
        if argv[1:3] == ["pr", "list"] and ("pr", argv[argv.index("--repo") + 1]) in fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="pr list down")
        if argv[1:3] == ["api", "graphql"]:
            vals = dict(a.split("=", 1) for a in argv if "=" in a and not a.startswith("query="))
            if ("graphql", f"{vals['owner']}/{vals['repo']}#{vals['n']}") in fail:
                return SimpleNamespace(returncode=1, stdout="", stderr="graphql down")
        if argv[1:3] == ["search", "issues"]:
            tier = argv[argv.index("--label") + 1]
            rows = [r for r in search if tier in [lab["name"] for lab in r["labels"]]]
        elif argv[1:3] == ["issue", "view"]:
            repo, number = argv[argv.index("--repo") + 1], argv[3]
            issue = issues.get(f"{repo}#{number}")
            if issue is None:
                return SimpleNamespace(returncode=1, stdout="", stderr="not found")
            rows = issue
        elif argv[1:3] == ["pr", "list"]:
            rows = []
        else:
            assert argv[1:3] == ["api", "graphql"], argv
            rows = {
                "data": {
                    "repository": {
                        "issue": {
                            "closedByPullRequestsReferences": {
                                "nodes": [],
                                "pageInfo": {"hasNextPage": False},
                            }
                        }
                    }
                }
            }
        return SimpleNamespace(returncode=0, stdout=json.dumps(rows), stderr="")

    return run


@pytest.fixture
def opener_state(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(backlog, "scoped_blocker_source", lambda: "absent")
    monkeypatch.setattr(backlog, "scoped_blocker_entries", lambda: {})
    monkeypatch.setattr(backlog, "load_scoped_blockers", lambda: set())
    monkeypatch.setattr(ts.time, "time", lambda: NOW)
    (tmp_path / "opener-core").mkdir()
    (tmp_path / "capability-program").mkdir()
    (tmp_path / "capability-program" / "triage-shadow.jsonl").write_text("")
    return tmp_path


def test_the_cycle_adds_the_opener_candidates_to_the_priority_search(opener_state):
    repo = backlog.SUPPORTED_REPOS[0]
    lower = repo.lower()
    _rounds(
        opener_state / "opener-core" / "rounds.jsonl",
        (
            NOW - 60,
            [
                (f"{lower}#1", "deferred"),  # same issue the search returns: never twice
                (f"{lower}#2", "deferred"),  # unlabelled: only the opener knows it
                (f"{lower}#3", "deferred"),  # closed since: left out
            ],
        ),
    )
    labels = [{"name": "priority:high"}]
    search = [
        {"repository": {"nameWithOwner": repo}, "number": 1, "title": "a", "labels": labels}
        | {"createdAt": "2026-01-01T00:00:00Z", "body": "x"}
    ]
    issues = {
        f"{lower}#2": {"number": 2, "title": "b", "labels": [], "createdAt": "2026-01-02T00:00:00Z"}
        | {"body": "y", "state": "OPEN"},
        f"{lower}#3": {"number": 3, "title": "c", "labels": [], "createdAt": "2026-01-03T00:00:00Z"}
        | {"body": "z", "state": "CLOSED"},
    }
    calls: list = []
    got = ts.discover_candidates(run=_fake_gh(search, issues, calls))
    assert [c["target"] for c in got] == [f"{repo}#1", f"{repo}#2"]
    # selected by the cap; added only what discovery kept (#3 closed since, so not added)
    assert ts.LAST_OPENER_EXTRA["selected"] == [f"{lower}#2", f"{lower}#3"]
    assert ts.LAST_OPENER_EXTRA["added"] == [f"{lower}#2"]
    assert "error" not in ts.LAST_OPENER_EXTRA
    # one view per selected issue, none for the issue the search already brought
    views = [c for c in calls if c[1:3] == ["issue", "view"]]
    assert sorted(c[3] for c in views) == ["2", "3"]


def _issue(n: int, labels: list) -> dict:
    return {"number": n, "title": "t", "labels": labels, "createdAt": "2026-01-01T00:00:00Z"} | {
        "body": "b"
    }


@pytest.mark.parametrize("failing", ["pr", "graphql"])
def test_a_failed_read_of_an_added_issue_drops_it_and_keeps_the_searched_ones(
    opener_state, failing
):
    searched, other = backlog.SUPPORTED_REPOS[0], backlog.SUPPORTED_REPOS[1]
    _rounds(opener_state / "opener-core" / "rounds.jsonl", (NOW - 60, [(f"{other}#7", "deferred")]))
    search = [{**_issue(1, [{"name": "priority:high"}]), "repository": {"nameWithOwner": searched}}]
    issues = {f"{other}#7".lower(): {**_issue(7, []), "state": "OPEN"}}
    fail = {("pr", other)} if failing == "pr" else {("graphql", f"{other}#7")}
    got = ts.discover_candidates(run=_fake_gh(search, issues, [], fail))
    assert [c["target"] for c in got] == [f"{searched}#1"]
    assert ts.LAST_OPENER_EXTRA["selected"] == [f"{other}#7".lower()]
    assert ts.LAST_OPENER_EXTRA["added"] == []
    assert ts.LAST_OPENER_EXTRA["error"].startswith("RuntimeError")


@pytest.mark.parametrize("failing", ["pr", "graphql"])
def test_a_failed_read_of_a_searched_issue_still_fails_the_cycle(opener_state, failing):
    searched = backlog.SUPPORTED_REPOS[0]
    search = [{**_issue(1, [{"name": "priority:high"}]), "repository": {"nameWithOwner": searched}}]
    fail = {("pr", searched)} if failing == "pr" else {("graphql", f"{searched}#1")}
    with pytest.raises(RuntimeError):
        ts.discover_candidates(run=_fake_gh(search, {}, [], fail))


def test_an_unreadable_opener_record_adds_nothing_and_says_why(opener_state):
    repo = backlog.SUPPORTED_REPOS[0]
    search = [
        {
            "repository": {"nameWithOwner": repo},
            "number": 1,
            "title": "a",
            "labels": [{"name": "priority:low"}],
            "createdAt": "2026-01-01T00:00:00Z",
            "body": "x",
        }
    ]
    got = ts.discover_candidates(run=_fake_gh(search, {}, []))  # no rounds.jsonl written
    assert [c["target"] for c in got] == [f"{repo}#1"]
    assert ts.LAST_OPENER_EXTRA["added"] == []
    assert ts.LAST_OPENER_EXTRA["error"].startswith("FileNotFoundError")


def test_the_cycle_row_records_what_was_added(tmp_path):
    row = ts.record_cycle(
        [],
        path=tmp_path / "c.jsonl",
        dispatch=False,
        annotations={"opener_extra": {"added": ["o/r#1"], "held_by_cap": 2, "considered": 5}},
    )
    stored = json.loads((tmp_path / "c.jsonl").read_text())
    assert stored["opener_extra"] == {"added": ["o/r#1"], "held_by_cap": 2, "considered": 5}
    assert row["opener_extra"]["held_by_cap"] == 2


# ---- the opener's triage wait: the detached pending pass (2026-12-10) ---------------------------


def _runner(calls: list):
    def run(**kw):
        calls.append([i["target"] for i in kw["backlog_items"]])
        return {
            "proposal": {
                "recommendations": [
                    {"target": i["target"], "action": "work_now", "priority": 1, "reason": "r"}
                    for i in kw["backlog_items"]
                ]
            },
            "role_run_id": "role:triage:x:1",
            "backend_run_id": "offload:x:1",
            "backend": "x",
        }

    return run


def test_the_pending_pass_triages_only_held_targets_without_a_verdict(opener_state, monkeypatch):
    monkeypatch.setattr(ts.time, "time_ns", lambda: int(NOW * 1e9))
    repo = backlog.SUPPORTED_REPOS[0]
    lower = repo.lower()
    corpus = opener_state / "capability-program" / "triage-shadow.jsonl"
    _corpus(corpus, {f"{lower}#2": "defer"}, NOW - 600)  # #2 got a verdict meanwhile
    issues = {
        f"{lower}#1": {**_issue(1, []), "state": "OPEN"},
        f"{lower}#2": {**_issue(2, []), "state": "OPEN"},
    }
    gh_calls: list = []
    role_calls: list = []
    row = ts.pending_pass(
        [f"{repo}#1", f"{repo}#2", f"{repo}#1"],
        run=_fake_gh([], issues, gh_calls),
        now=NOW,
        runner=_runner(role_calls),
    )
    assert role_calls == [[f"{repo}#1"]]  # one call, only the unverdicted target, once
    assert [c[3] for c in gh_calls if c[1:3] == ["issue", "view"]] == ["1"]
    assert row["pass"] == ts.OPENER_WAIT_PASS and row["live_proposal"] is True
    assert row["opener_wait"] == {
        "requested": [f"{lower}#1", f"{lower}#2"],
        "due": [f"{lower}#1"],
        "read_errors": [],
    }
    # verdicts only: no rule pick (outcomes' rule-pick drain), no ranking for consume()
    assert row["rule_pick"] is None
    assert not ts.ranking_path().exists()
    # the opener's start hook now sees the verdict this pass wrote
    import lane_hooks

    assert lane_hooks.triage_verdict(f"{repo}#1", path=corpus, now=NOW + 60)["action"] == "work_now"


def test_a_pending_pass_with_everything_verdicted_makes_no_call(opener_state):
    repo = backlog.SUPPORTED_REPOS[0]
    corpus = opener_state / "capability-program" / "triage-shadow.jsonl"
    _corpus(corpus, {f"{repo}#1".lower(): "work_now"}, NOW - 60)
    role_calls: list = []
    got = ts.pending_pass(
        [f"{repo}#1"], run=_fake_gh([], {}, []), now=NOW, runner=_runner(role_calls)
    )
    assert role_calls == [] and got["skipped"].startswith("every target")
    assert ts.pending_pass([], runner=_runner(role_calls)) == {"skipped": "no targets"}


def test_pending_rows_stay_out_of_the_ordering_comparison(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    path = tmp_path / "c.jsonl"
    ts.record_cycle(
        [{"target": "o/r#1"}],
        path=path,
        runner=_runner([]),
        comparison=False,
        annotations={"pass": ts.OPENER_WAIT_PASS},
    )
    assert ts.summary(path)["cycles"] == 0  # a verdict pass is not an opener ordering snapshot
    ts.record_cycle([], path=path, dispatch=False)
    assert ts.summary(path)["cycles"] == 1


def test_the_hourly_cycle_also_picks_up_a_held_target(files):
    rounds, corpus = files
    _rounds(rounds, (NOW - 60, [("o/r#1", "triage-wait")]))
    got = ts.opener_unverdicted_targets(set(), now=NOW, rounds=rounds, corpus=corpus)
    assert got["selected"] == ["o/r#1"]


def test_the_pending_cli_obeys_the_kill_switch(monkeypatch, capsys):
    monkeypatch.setenv("ORCH_TRIAGE_SHADOW", "0")
    monkeypatch.setattr(ts, "pending_pass", lambda *a, **k: pytest.fail("ran with the switch off"))
    assert ts.main(["--pending", "o/r#1"]) == 0
    assert "disabled" in capsys.readouterr().out


@pytest.mark.parametrize(
    "result, code",
    [
        ({"pass": "opener-wait", "errors": []}, 0),
        ({"pass": "opener-wait", "errors": ["triage proposal did not cover"]}, 1),
        ({"pass": "opener-wait", "errors": [], "read_errors": ["o/r#2: issue read failed"]}, 1),
        (RuntimeError("issue search failed"), 1),
    ],
)
def test_the_pending_cli_prints_the_row_and_exits_on_its_errors(monkeypatch, capsys, result, code):
    monkeypatch.delenv("ORCH_TRIAGE_SHADOW", raising=False)
    seen = []

    def fake(targets):
        seen.append(targets)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(ts, "pending_pass", fake)
    assert ts.main(["--pending", "o/r#1", "o/r#2"]) == code
    assert seen == [["o/r#1", "o/r#2"]]
    out = json.loads(capsys.readouterr().out)
    assert out["pass"] == ts.OPENER_WAIT_PASS
    if isinstance(result, Exception):
        assert out["error"] == "issue search failed"


def test_an_unreadable_held_issue_is_an_error_not_a_skip(opener_state, monkeypatch):
    monkeypatch.setattr(ts.time, "time_ns", lambda: int(NOW * 1e9))
    repo = backlog.SUPPORTED_REPOS[0]
    lower = repo.lower()
    issues = {f"{lower}#1": {**_issue(1, []), "state": "OPEN"}}  # #2 is unreadable
    role_calls: list = []
    row = ts.pending_pass(
        [f"{repo}#1", f"{repo}#2"],
        run=_fake_gh([], issues, []),
        now=NOW,
        runner=_runner(role_calls),
    )
    assert role_calls == [[f"{repo}#1"]]  # the readable one is still judged
    assert row["read_errors"] == [f"{lower}#2: issue read failed (not found)"]
    only_bad = ts.pending_pass(
        [f"{repo}#2"], run=_fake_gh([], {}, []), now=NOW, runner=_runner(role_calls)
    )
    assert "skipped" not in only_bad and only_bad["errors"][0].startswith(f"{lower}#2")
    closed = {f"{lower}#3": {**_issue(3, []), "state": "CLOSED"}}
    gone = ts.pending_pass(
        [f"{repo}#3"], run=_fake_gh([], closed, []), now=NOW, runner=_runner(role_calls)
    )
    assert gone["skipped"].startswith("no requested target")  # closed is a skip, not an error


def test_an_explicit_corpus_keeps_its_lock_beside_it(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "absent"))  # default dir never created
    corpus = tmp_path / "elsewhere" / "triage-shadow.jsonl"
    got = ts.pending_pass(["o/r#1"], path=corpus, run=_fake_gh([], {}, []), now=NOW)
    assert (tmp_path / "elsewhere" / "triage-pending.lock").exists()
    assert not (tmp_path / "absent").exists()
    assert got["errors"][0].startswith("o/r#1")


def test_a_second_pending_pass_waits_for_the_first_and_then_skips_its_verdicts(
    opener_state, monkeypatch
):
    """Two rounds' passes overlapping on one target make ONE role call: the lock serialises them
    and the second re-reads the corpus after the first wrote its verdict."""
    import threading

    monkeypatch.setattr(ts.time, "time_ns", lambda: int(NOW * 1e9))
    repo = backlog.SUPPORTED_REPOS[0]
    issues = {f"{repo.lower()}#1": {**_issue(1, []), "state": "OPEN"}}
    entered, release = threading.Event(), threading.Event()
    role_calls: list = []
    plain = _runner(role_calls)

    def slow(**kw):
        entered.set()
        assert release.wait(10)
        return plain(**kw)

    results: dict = {}

    def first():
        results["first"] = ts.pending_pass(
            [f"{repo}#1"], run=_fake_gh([], issues, []), now=NOW, runner=slow
        )

    def second():
        results["second"] = ts.pending_pass(
            [f"{repo}#1"], run=_fake_gh([], issues, []), now=NOW, runner=plain
        )

    t1 = threading.Thread(target=first)
    t1.start()
    assert entered.wait(10)  # the first pass holds the lock inside its role call
    t2 = threading.Thread(target=second)
    t2.start()
    t2.join(0.5)
    assert t2.is_alive()  # blocked on the lock, not judging in parallel
    release.set()
    t1.join(10)
    t2.join(10)
    assert role_calls == [[f"{repo}#1"]]
    assert results["second"]["skipped"].startswith("every target")
