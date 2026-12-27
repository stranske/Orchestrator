"""The five tests the owner set on 2026-12-25, each on what its capability is FOR.

research-usage-guard: refusals only, and no false alarm. offload: what the lanes did with the answers.
value-chain-monitor: a capability changed and then better. codemod-campaign: the next three batches.
capability-admission-gate: incomplete capabilities it really stopped (its CI half is in
test_capability_admission.py).
"""

from __future__ import annotations

import json
import sqlite3

import pytest

import admission_catches
import campaign_trial
import capabilities
import feedback
import renewal_conditions
import research_usage_guard as guard
import review_outcomes
import value_chain_monitor as monitor

NOW = 1_800_000_000
DAY = 86_400


@pytest.fixture()
def brain(tmp_path):
    path = tmp_path / "brain.db"
    con = sqlite3.connect(path)
    con.executescript(feedback.SCHEMA)
    con.executescript(guard.SCHEMA)
    yield con, path
    con.close()


def _review(con, exp, run_id, ts, agent="gemini"):
    con.execute(
        "INSERT INTO runs(run_id,ts,agent,task_type,experiment_id) VALUES (?,?,?,'review',?)",
        (run_id, ts, agent, exp),
    )


def _request(con, key, ts, decision, *, signature="s", reason="", exp="tick-1-o-r-1", count=2):
    con.execute(
        "INSERT INTO research_usage_opportunities(opportunity_id,ts,exp_id,repo,subject,signature,"
        "decision,reason,estimated_prompt_bytes,estimated_prompt_tokens,evaluator_count,is_manual,"
        "is_missing_spec) VALUES (?,?,?,'o/r','s',?,?,?,1,1,?,0,0)",
        (key, ts, exp, signature, decision, reason, count),
    )


# ---------------------------------------------------------------- research-usage-guard


def test_a_pair_arms_own_reviewer_is_not_an_evaluator_too_many(brain):
    con, _ = brain
    exp = "tick-1799990000-owner-repo-7"
    _review(con, exp, f"{exp}:member:a--one", NOW - 100, "codex")
    _review(con, exp, f"{exp}:eval:gemini", NOW - 90, "gemini")
    _review(con, exp, f"{exp}:eval:muse", NOW - 80, "muse")
    got = guard.observe_recent_research_usage(conn=con, window_days=7, now=NOW)
    assert (got["evaluator_calls"], got["active_alert_count"]) == (2, 0)
    _review(con, exp, f"{exp}:eval:cursor", NOW - 70, "cursor")
    wide = guard.observe_recent_research_usage(conn=con, window_days=7, now=NOW)
    assert [(a["type"], a["experiments"]) for a in wide["alerts"]] == [
        ("observed_wide_research_panels", [exp])
    ]


def test_an_alarm_is_false_only_when_every_evaluator_was_admitted(brain):
    con, _ = brain
    exp = "tick-1799990000-owner-repo-7"
    for agent in ("gemini", "muse", "cursor"):
        _review(con, exp, f"{exp}:eval:{agent}", NOW - 100, agent)
    _request(con, "a", NOW - 200, "admitted", exp=exp, count=2)
    got = guard.false_alarms(since=NOW - 2 * DAY, now=NOW, conn=con)
    assert (len(got["real"]), got["false"]) == (1, [])
    _request(con, "b", NOW - 190, "admitted", exp=exp, count=1)
    got = guard.false_alarms(since=NOW - 2 * DAY, now=NOW, conn=con)
    assert (got["real"], len(got["false"])) == ([], 1)


def test_a_later_admission_or_run_does_not_change_an_earlier_alarm(brain):
    con, _ = brain
    real, false = "tick-1799990000-owner-repo-7", "tick-1799990000-owner-repo-8"
    for exp, count in ((real, 2), (false, 3)):
        for agent in ("gemini", "muse", "cursor"):
            _review(con, exp, f"{exp}:eval:{agent}", NOW - DAY - 100, agent)
        _request(con, exp, NOW - DAY - 200, "admitted", exp=exp, count=count)

    def replay():
        got = guard.false_alarms(since=NOW - 2 * DAY, now=NOW, conn=con)
        return len(got["real"]), len(got["false"])

    before = replay()
    assert before == (1, 0)  # one alarm names both; the experiment past its admission makes it real
    _request(con, "later", NOW - 500, "admitted", exp=real, count=1)
    assert replay() == before
    con.execute("DELETE FROM runs WHERE experiment_id=?", (real,))
    assert replay() == (0, 1)
    _review(con, false, f"{false}:eval:vibe", NOW - 400, "vibe")
    assert replay() == (0, 1)


def test_the_guards_success_is_a_refusal_and_an_ordinary_admission_is_not_its_work(brain):
    con, _ = brain
    since = NOW - 90 * DAY
    _request(con, "a", NOW - 9, "admitted", signature="one")
    quiet = monitor._research_usage_guard_population(con, since, NOW)
    assert (quiet["demand"], quiet["situation_chain"]["outcome_success"]) == (0, 0)
    _request(con, "b", NOW - 8, "duplicate", signature="one")
    _request(con, "c", NOW - 7, "deferred", signature="two", reason="daily_token_limit")
    _request(con, "d", NOW - 6, "deferred", signature="three", reason="research_arm_disabled")
    _request(con, "e", NOW - 5, "admitted", signature="one")  # a repeat it should have refused
    _request(con, "f", 0, "missing-spec-objective-only")
    got = monitor._research_usage_guard_population(con, since, NOW)
    chain = got["situation_chain"]
    assert (got["demand"], got["usable"], chain["acted_on"]) == (3, 2, 2)
    assert (chain["outcome"], chain["outcome_success"], chain["outcome_no_merge"]) == (1, 1, 1)


def test_thirty_days_without_a_false_alarm_is_the_guards_test(monkeypatch):
    alarms = {"real": ["2027-01-02 x"], "false": []}
    monkeypatch.setattr(guard, "false_alarms", lambda **_kw: alarms)
    read = renewal_conditions.guard_no_false_alarm
    params = {"since": NOW - 29 * DAY}
    assert read(params, held_since=0, now=NOW)["state"] == "waiting"
    assert read({"since": NOW - 30 * DAY}, held_since=0, now=NOW)["state"] == "pass"
    alarms["false"].append("2027-01-03 y")
    assert read(params, held_since=0, now=NOW)["state"] == "fail"


# ---------------------------------------------------------------- offload


def _rounds(state, rows):
    state.mkdir(parents=True, exist_ok=True)
    (state / "rounds.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def _iso(ts):
    return monitor.datetime.fromtimestamp(ts, tz=monitor.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _fate(*events):
    nodes = [{"__typename": kind, "createdAt": _iso(ts)} for kind, ts in events]
    return {"timelineItems": {"nodes": nodes}}


@pytest.fixture()
def lanes(brain, tmp_path, monkeypatch):
    con, path = brain
    for run_id, agent in (("j1", "gemini"), ("j2", "gemini"), ("j3", "codex"), ("s1", "cursor")):
        con.execute(
            "INSERT INTO runs(run_id,ts,agent,mode,task_type) VALUES (?,?,?,'offload','triage')",
            (run_id, NOW - 9 * DAY, agent),
        )
    con.commit()
    closer, opener = tmp_path / "closer", tmp_path / "opener"

    def close(ts, target, run_id, action="close-met", **extra):
        item = {"action": action, "target": target, "judge": {"run_id": run_id}, **extra}
        return {"ts": _iso(ts), "items": [item]}

    _rounds(
        closer,
        [
            close(NOW - 8 * DAY, "o/r#1", "j1"),
            close(NOW - 7 * DAY, "o/r#1", "j2"),
            close(NOW - 6 * DAY, "o/r#2", "j3"),
            close(NOW - 6 * DAY, "o/r#3", "j3", action="judge"),
            close(NOW - 6 * DAY, "o/r#4", "not-an-offload"),
        ],
    )
    _rounds(
        opener,
        [
            {
                "ts": _iso(NOW - 5 * DAY),
                "items": [{"action": "start", "target": "o/r#5", "run_id": "s1"}],
            }
        ],
    )
    monkeypatch.setattr(review_outcomes, "closer_state", lambda: closer)
    monkeypatch.setattr(review_outcomes, "opener_state", lambda: opener)
    return con, path


def test_an_offload_is_acted_on_when_a_lane_did_something_with_its_answer(lanes):
    con, _ = lanes
    got = review_outcomes.lane_use(con, NOW - 90 * DAY, NOW)
    assert got["acted_on"] == 4  # j1, j2, j3 closed; s1 started; `judge` alone acts on nothing
    assert [(c["target"], c["run_id"]) for c in got["closures"]] == [
        ("o/r#1", "j1"),
        ("o/r#1", "j2"),
        ("o/r#2", "j3"),
    ]


def test_one_reopen_overturns_one_judgement_and_an_unread_issue_is_not_a_success(
    lanes, monkeypatch
):
    con, path = lanes
    fates = {
        "o/r#1": _fate(
            ("ClosedEvent", NOW - 8 * DAY - 60),
            ("ReopenedEvent", NOW - 8 * DAY + 60),
            ("ClosedEvent", NOW - 7 * DAY - 60),
        ),
        "o/r#2": None,
    }
    monkeypatch.setattr(review_outcomes, "issue_fates", lambda issues, _gh=None: fates)
    closures = review_outcomes.lane_use(con, NOW - 90 * DAY, NOW)["closures"]
    got = {c["run_id"]: c["reopened"] for c in review_outcomes.reopened_since(closures)}
    assert got == {"j1": True, "j2": False, "j3": None}
    chain = monitor._offload_use(path, NOW, lambda args: (False, "", ""))
    assert (chain["outcome"], chain["outcome_open"], chain["outcome_success"]) == (2, 1, 1)
    assert "gemini 1 of 2" in chain["success_scope"]


def test_a_later_reopen_counts_against_the_later_judgement_only(lanes, monkeypatch):
    con, _ = lanes
    fates = {
        "o/r#1": _fate(
            ("ClosedEvent", NOW - 8 * DAY - 60),
            ("ClosedEvent", NOW - 7 * DAY - 60),
            ("ReopenedEvent", NOW - 6 * DAY),
        )
    }
    monkeypatch.setattr(
        review_outcomes, "issue_fates", lambda issues, _gh=None: {**fates, "o/r#2": None}
    )
    closures = review_outcomes.lane_use(con, NOW - 90 * DAY, NOW)["closures"]
    got = {c["run_id"]: c["reopened"] for c in review_outcomes.reopened_since(closures)}
    assert got == {"j1": False, "j2": True, "j3": None}


def test_an_agent_past_the_reopen_bar_is_named_only_over_a_hundred_closures(lanes, monkeypatch):
    _, path = lanes

    def use(n, bad):
        rows = [
            {
                "target": f"o/r#{i}",
                "run_id": str(i),
                "agent": "muse",
                "ts": NOW,
                "reopened": i < bad,
            }
            for i in range(n)
        ]
        monkeypatch.setattr(
            review_outcomes, "lane_use", lambda *_a: {"acted_on": n, "closures": rows}
        )
        monkeypatch.setattr(review_outcomes, "reopened_since", lambda rows, gh=None: rows)
        return monitor._offload_use(path, NOW, lambda args: (False, "", ""))["success_scope"]

    assert use(99, 50).endswith("over 5% on 100+: none")
    assert use(100, 5).endswith("over 5% on 100+: none")
    assert use(100, 6).endswith("over 5% on 100+: muse")


def test_unreadable_lane_rounds_leave_offload_unmeasured(brain, tmp_path, monkeypatch):
    _, path = brain
    monkeypatch.setattr(review_outcomes, "closer_state", lambda: tmp_path / "none")
    monkeypatch.setattr(review_outcomes, "opener_state", lambda: tmp_path / "none")
    assert monitor._offload_use(path, NOW, lambda args: (False, "", ""))["acted_on"] is None


def test_rounds_nobody_could_parse_are_unread_and_an_empty_round_is_a_zero(
    brain, tmp_path, monkeypatch
):
    con, _ = brain
    state = tmp_path / "lane"
    monkeypatch.setattr(review_outcomes, "closer_state", lambda: state)
    monkeypatch.setattr(review_outcomes, "opener_state", lambda: tmp_path / "none")
    _rounds(state, [])
    (state / "rounds.jsonl").write_text("{cut\nnot json\n")
    assert review_outcomes.lane_use(con, 0, NOW) is None
    _rounds(state, [{"ts": _iso(NOW - DAY), "items": []}])
    assert review_outcomes.lane_use(con, 0, NOW) == {"acted_on": 0, "closures": []}


# ---------------------------------------------------------------- value-chain-monitor


def _files(*paths, more=False):
    return {"nodes": [{"path": p} for p in paths], "pageInfo": {"hasNextPage": more}}


def test_a_change_to_the_count_is_not_a_change_to_the_capability():
    changed = monitor.changed_capability
    assert changed(_files("src/dispatcher.py", "tests/test_dispatcher.py")) is True
    assert changed(_files("src/router.py", "src/value_chain_monitor.py")) is False
    assert changed(_files("src/admission_catches.py")) is False
    assert changed(_files("tests/test_router.py", "ARCHITECTURE.md")) is False
    assert changed(_files("src/router.py", more=True)) is None
    assert changed(None) is None


def test_the_monitors_success_is_a_capability_changed_and_then_better():
    rows = [
        {"capability": "one", "first_break": "works"},
        {"capability": "two", "first_break": "not_invoked"},
    ]

    def cite(pr, cap, changed):
        return {
            "pr": pr,
            "merged_at": NOW - pr,
            "rows": [(cap, "not_acted_on")],
            "changed_capability": changed,
        }

    cites = [
        cite(1, "one", True),
        cite(2, "one", False),
        cite(3, "two", True),
        cite(4, "one", None),
    ]
    got = monitor.monitor_citation_chain(cites, rows, {"three": (True, NOW), "four": (False, NOW)})
    assert (got["acted_on"], got["outcome"], got["outcome_success"]) == (6, 6, 2)
    assert got["improved"] == {"one": NOW - 1, "three": NOW}
    assert got["citations_unread"] == 1
    # Past the window's start only the list of improvements still holds them.
    tests = {"three": (True, NOW), "four": (False, NOW - 9)}
    late = monitor.monitor_citation_chain(cites, rows, tests, NOW)
    assert (late["acted_on"], late["outcome"], late["outcome_success"]) == (1, 1, 1)
    assert late["improved"] == got["improved"] and late["citations_unread"] == 0


def test_an_improvement_outlives_the_window_until_the_owners_test_ends():
    decided, stop = 1_798_156_800, 1_806_537_600  # 2026-12-25 to the end of 2027-03-31
    assert monitor.improvements_since(stop + 9 * DAY) <= decided
    assert monitor.improvements_since(decided) == decided - monitor.WINDOW_DAYS * DAY


def test_only_a_settled_test_held_since_the_program_counts():
    held = monitor.IMPROVEMENT_HOLDS_SINCE

    def row(**extra):
        event = {
            "type": capabilities.CONDITION_SETTLED_EVENT,
            "verdict": "pass",
            "probe": "strategy_comparison",
            "held_since": held,
            "timestamp": held + DAY,
        }
        return {"event_history": [{**event, **extra}]}

    ledger = {
        "good": row(),
        "failed": row(verdict="fail"),
        "decided": row(verdict="decided"),
        "older": row(held_since=held - 1),
        "measured": row(probe="value_chain_measured"),
    }
    got = monitor.tests_passed(ledger, held, held + 2 * DAY)
    assert got == {"good": (True, held + DAY), "failed": (False, held + DAY)}
    stamps = {"redirect-plan": 5, "redirect-policy": 9, "z": 1}
    assert monitor.tested_as_one(stamps) == {"redirect-plan": 9, "z": 1}


def test_three_improvements_since_the_decision_is_the_monitors_test(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))

    def read(improved, now=NOW):
        row = {"capability": "value-chain-monitor", "improved": improved}
        chain = {"generated_at": NOW - 60, "rows": [row]}
        (tmp_path / "switch-review.json").write_text(json.dumps({"value_chain": chain}))
        params = {"need": 3, "since": NOW - DAY, "stop_at": NOW + DAY}
        return renewal_conditions.monitor_improvements(params, held_since=0, now=now)["state"]

    old = {"a": NOW - 2 * DAY, "b": NOW, "c": NOW}
    assert read(old) == "waiting"
    assert read({**old, "d": NOW}) == "pass"
    assert read(old, now=NOW + DAY) == "fail"
    assert read(None) == "unmeasured"


# ---------------------------------------------------------------- codemod-campaign


def _batch(
    name="b", ours=1.0, usual=2.0, repairs=(0, 0), dispatched=2, complete=True, unread=(0, 0)
):
    def arm(hours, fixes, **extra):
        return {"median_hours_to_close": hours, "repairs": fixes, "issues": 3, **extra}

    return {
        "campaign_id": name,
        "complete": complete,
        "arms": {
            "range": arm(ours, repairs[0], dispatched=dispatched, closures_unread=unread[0]),
            "usual": arm(usual, repairs[1], closures_unread=unread[1]),
        },
    }


@pytest.mark.parametrize(
    ("batch", "verdict"),
    [
        (_batch(), "met"),
        (_batch(ours=2.0), "not_met"),
        (_batch(repairs=(1, 0)), "not_met"),
        (_batch(ours=None), "not_met"),
        (_batch(complete=False), "open"),
        (_batch(repairs=(None, 0)), "unread"),
        (_batch(usual=None), "met"),  # read, and none of the usual side closed in 30 days
        (_batch(ours=None, usual=None), "not_met"),
        (_batch(ours=None, unread=(1, 0)), "unread"),
        (_batch(usual=None, unread=(0, 3)), "unread"),
        (_batch(ours=9.0, dispatched=0), "never_launched"),
    ],
)
def test_a_batch_is_met_only_when_faster_with_no_more_repairs(batch, verdict):
    assert campaign_trial.batch_verdict(batch)[0] == verdict


def test_three_batches_in_a_row_or_the_recipe_retires():
    def read(*verdicts, now=NOW, at=NOW):
        rows = [
            {"verdict": v, "line": str(i), "assigned_ts": at + i} for i, v in enumerate(verdicts)
        ]
        return campaign_trial.bar_reading(rows, now=now)["state"]

    stop = campaign_trial.bar_stop()
    assert monitor.datetime.fromtimestamp(stop, tz=monitor.timezone.utc).isoformat() == (
        "2027-04-01T00:00:00+00:00"
    )
    won = ("met", "met", "met")
    assert read(*won, at=stop - 3, now=stop + DAY) == "pass"
    assert read(*won, at=stop - 2, now=stop + DAY) == "fail"  # the third came after the stop
    assert read() == read("met", "met", "open") == "waiting"
    assert read("met", "never_launched", "met", "met") == "pass"
    assert read("met", "met", "met", "not_met") == "pass"  # only the first three are the test
    assert read("met", "not_met") == "fail"
    assert read("met", "unread") == read("met", "unread", now=stop) == "unmeasured"
    assert read(now=stop) == read("met", "met", now=stop) == "fail"


def test_batches_are_read_from_the_trials_own_tables(brain):
    con, path = brain
    con.execute(campaign_trial.MEMBERS_DDL)
    con.execute(campaign_trial.EVENTS_DDL)
    for cid, at in (("old", NOW - 9 * DAY), ("new", NOW - DAY)):
        for target, arm in ((f"o/{cid}#1", "range"), (f"o/{cid}#2", "usual")):
            con.execute(
                "INSERT INTO campaign_trial_members VALUES (?,?,?,'k','t',?,?,'s',?)",
                (cid, target, arm, at, at, at),
            )
        con.execute(
            "INSERT INTO campaign_trial_events VALUES (?,?,'dispatched',?,NULL)",
            (cid, f"o/{cid}#1", at),
        )
    con.commit()

    def outcome(target, _filed):
        fast = target.endswith("#1")
        return {
            "target": target,
            "closed": True,
            "hours_to_close": 1.0 if fast else 2.0,
            "rounds": 1,
            "repairs": 0,
            "closed_unmerged": 0,
        }

    got = campaign_trial.batch_verdicts(path, now=NOW, since=NOW - 2 * DAY, outcome_fn=outcome)
    assert [(b["campaign_id"], b["verdict"]) for b in got] == [("new", "met")]
    chain = monitor._campaign_chain(got)
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (1, 1, 1)
    assert monitor._campaign_chain(None)["acted_on"] is None
    rows = [
        {"arm": arm, "closed": closed} for arm in ("range", "usual") for closed in (None, False)
    ]
    arms = campaign_trial.compare(rows, now=NOW, first_ts=0)["arms"]
    assert [arms[a]["closures_unread"] for a in ("range", "usual")] == [1, 1]


def test_an_unread_ledger_leaves_the_trial_on_and_says_so(monkeypatch, capsys):
    def broken(*_a, **_k):
        raise ValueError("cut short")

    monkeypatch.setattr(capabilities, "load_declared", broken)
    assert campaign_trial.retired() is False
    said = capsys.readouterr().err
    assert "cut short" in said and str(capabilities.REG) in said


def test_a_retirement_by_decision_ends_the_trial(monkeypatch):
    monkeypatch.delenv(campaign_trial.ENV_FLAG, raising=False)
    row = {"status": "generated", "event_history": []}
    monkeypatch.setattr(capabilities, "load_declared", lambda *_a, **_k: {"codemod-campaign": row})
    assert campaign_trial.retired() is False
    row["status"] = "retired"
    assert campaign_trial.retired() is True and campaign_trial.enabled() is False


# ---------------------------------------------------------------- capability-admission-gate


CAUGHT = "FAILED tests/test_capability_admission.py::" + admission_catches.GATE_TESTS[0]


class _Hub:
    """GitHub as the scan reads it: red runs, their failing job, its log, the commit's files, the PR."""

    def __init__(self):
        self.logs: dict[int, str | None] = {70: CAUGHT}
        self.files = {70: ["src/capabilities.py"]}
        self.run_created: dict[int, str] = {}
        self.pulls = {
            7: {"number": 7, "state": "open", "created_at": "2027-01-01", "merged_at": None}
        }
        self.asked: list[str] = []

    def __call__(self, args):
        text = " ".join(args)
        self.asked.append(text)
        got: object
        if text.endswith("/logs"):
            log = self.logs[int(text.split("/jobs/")[1].split("/")[0])]
            return log is not None, log or "", "gone"
        if "/jobs?" in text:
            run = int(text.split("/runs/")[1].split("/")[0])
            got = {"total_count": 1, "jobs": [{"id": run, "conclusion": "failure"}]}
        elif "/compare/" in text:
            run = int(text.rsplit("sha", 1)[1])
            names = [{"filename": name} for name in self.files[run]]
            got = {"files": names[:300], "merge_base_commit": {"sha": "base"}}
        elif "/contents/" in text:
            name, ref = text.split("/contents/")[1].split("?ref=")
            changed = ref != "base" and name in self.files[int(ref[len("sha") :])]
            got = {"sha": f"{name} {'new' if changed else 'old'}"}
        elif "head=" in text:
            number = int(text.split("head=stranske:b")[1].split()[0])
            got = [self.pulls[number]] if number in self.pulls else []
        elif "/pulls/" in text:
            got = self.pulls[int(text.rsplit("/", 1)[1])]
        else:
            page = int(text.rsplit("page=", 1)[1])
            runs = [
                {
                    "id": run,
                    "head_branch": f"b{run // 10}",
                    "head_sha": f"sha{run}",
                    "head_repository": {"owner": {"login": "stranske"}},
                    "created_at": self.run_created.get(run, "2027-01-02"),
                }
                for run in sorted(self.logs)
            ]
            got = {"total_count": len(runs), "workflow_runs": runs[100 * (page - 1) : 100 * page]}
        return True, json.dumps(got), ""


@pytest.fixture()
def kept(tmp_path, monkeypatch):
    path = tmp_path / "catches.json"
    monkeypatch.setenv(admission_catches.STATE_ENV, str(path))
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    return path


def _caught(now=NOW):
    got = admission_catches.catches(admission_catches.DECIDED_AT, now)
    return got and (got["caught"], got["completed"], got["gate_edited"], got["unread"])


def test_a_red_run_on_the_gates_test_is_a_catch_and_is_kept(kept):
    assert _caught() is None  # never scanned: unmeasured, not zero
    hub = _Hub()
    admission_catches.scan(hub, now=NOW)
    assert _caught() == (1, 0, 0, 0)
    hub.pulls[7]["merged_at"] = "2027-01-03"
    hub.logs = {}  # the log has expired; the answer was kept
    admission_catches.scan(hub, now=NOW + DAY)
    assert _caught() == (1, 1, 0, 0)


def test_a_stamp_from_the_future_does_not_end_the_search(kept):
    hub = _Hub()
    admission_catches.scan(hub, now=NOW + 99 * DAY)
    admission_catches.scan(hub, now=NOW)
    listed = [text for text in hub.asked if "created=" in text]
    assert "created=>=2026-12-25T00:00:00Z" in listed[-1]
    admission_catches.scan(hub, now=NOW + DAY)  # a run may end red after the scan that saw it start
    listed = [text for text in hub.asked if "created=" in text]
    assert f"created=>={_iso(NOW - admission_catches.OVERLAP_S)}" in listed[-1]


def test_a_section_without_a_github_reader_writes_nothing(kept, monkeypatch):
    import capability_admission
    import switch_review

    monkeypatch.setenv("ORCH_SWITCH_REVIEW_ADMISSION", "1")
    rep = {"rows": [], "total": 0, "enforced_total": 0, "enforced_failing": []}
    monkeypatch.setattr(capability_admission, "report", lambda **_kw: rep)
    assert switch_review.capability_admission_section(now=NOW)["catches"] is None
    assert not kept.exists()
    got = switch_review.capability_admission_section(now=NOW, gh=_Hub())
    assert got["catches"]["caught"] == 1 and got["catch_error"] is None


def test_an_unread_log_is_tried_again_even_when_its_pull_request_never_moves(kept):
    hub = _Hub()
    log, hub.logs[70] = hub.logs[70], None
    admission_catches.scan(hub, now=NOW)
    assert _caught() == (0, 0, 0, 1)
    hub.logs[70] = log
    list_nothing = hub.__call__

    def quiet(args):
        if "created=" in " ".join(args):
            return True, json.dumps({"total_count": 0, "workflow_runs": []}), ""
        return list_nothing(args)

    admission_catches.scan(quiet, now=NOW + DAY)
    assert _caught() == (1, 0, 0, 0)


def test_other_failures_and_changes_to_the_gate_itself_are_not_catches(kept):
    hub = _Hub()
    hub.logs = {
        70: "FAILED tests/test_capability_admission.py::test_waivers_are_bounded",
        80: CAUGHT,  # red because main is: this commit declared nothing
        90: CAUGHT,
        100: CAUGHT,
    }
    hub.files = {
        80: ["src/router.py"],
        90: ["src/capabilities.py", "src/capability_admission.py"],
        # Cut short by GitHub before the edit to the gate.
        100: ["src/capabilities.py", *["x"] * 299, "tests/test_capability_admission.py"],
    }
    hub.pulls = {n: {**hub.pulls[7], "number": n} for n in (7, 8, 9, 10)}
    admission_catches.scan(hub, now=NOW)
    assert _caught() == (0, 0, 2, 0)


def test_the_run_names_the_catch_not_what_its_pull_request_changes_today(kept):
    """A PR opened before the decision, whose declaration was withdrawn before the first scan."""
    hub = _Hub()
    hub.pulls[7].update(created_at="2026-12-20", state="closed")
    admission_catches.scan(hub, now=NOW)
    assert _caught() == (1, 1, 0, 0)
    hub.pulls[7]["state"] = "open"
    admission_catches.scan(hub, now=NOW + DAY)
    assert _caught() == (1, 0, 0, 0)


def test_a_catch_in_a_file_list_github_cut_short_is_still_a_catch(kept):
    hub = _Hub()
    hub.files[70] = ["x"] * 300 + ["src/capabilities.py"]
    admission_catches.scan(hub, now=NOW)
    assert _caught() == (1, 0, 0, 0)


def test_a_red_run_past_the_first_page_is_read(kept):
    hub = _Hub()
    hub.logs = {**{run: "other" for run in range(1000, 1100)}, 7000: CAUGHT}
    hub.files = {7000: ["src/capabilities.py"]}
    hub.pulls = {700: {**hub.pulls[7], "number": 700}}
    admission_catches.scan(hub, now=NOW)
    assert _caught() == (1, 0, 0, 0)


def test_a_preflight_that_named_a_missing_part_and_later_named_none_is_a_catch(kept, tmp_path):
    import capability_admission

    def ran(cid, missing, at):
        result = {"capability_id": cid, "declarable_missing": missing}
        assert capability_admission.record_preflight_run(result, now=at) is None

    ran("fixed", ["kill_switch"], NOW - 9)
    ran("fixed", [], NOW - 8)
    ran("clean", [], NOW - 7)
    ran("dropped", ["findable"], NOW - 6)
    assert admission_catches.preflight_catches(NOW - DAY, NOW) == ["fixed"]


def test_no_catch_in_five_new_capabilities_or_by_the_stop_retires_the_gate(kept, monkeypatch):
    new = {"n": 4}

    def ledger(*_a, **_k):
        event = {"type": "declaration_registered", "timestamp": NOW - 9}
        return {f"c{i}": {"event_history": [event]} for i in range(new["n"])}

    monkeypatch.setattr(capabilities, "load_declared", ledger)
    hub = _Hub()
    hub.logs = {70: "nothing"}
    read = admission_catches.reading
    assert read(now=NOW)["state"] == "unmeasured"
    admission_catches.scan(hub, now=NOW)
    assert read(now=NOW)["state"] == "waiting"
    assert read(now=NOW, stop=NOW - 1)["state"] == "fail"
    new["n"] = 5
    assert read(now=NOW)["state"] == "fail"
    hub.logs = {71: None}
    admission_catches.scan(hub, now=NOW)
    assert read(now=NOW)["state"] == "unmeasured"  # an unread red run could be the catch
    hub.logs, hub.files = {71: CAUGHT}, {71: ["src/capabilities.py"]}
    admission_catches.scan(hub, now=NOW)
    # An open PR caught before the fifth registration has not been fixed or withdrawn yet.
    assert read(now=NOW)["state"] == "waiting"
    assert read(now=NOW, stop=NOW - 1)["state"] == "fail"
    hub.pulls[7]["merged_at"] = "2027-01-03"
    admission_catches.scan(hub, now=NOW)
    assert read(now=NOW)["state"] == "pass"


def test_post_cutoff_or_open_catch_does_not_pass_the_renewal_test(kept, monkeypatch):
    fifth = NOW - 10 * DAY
    stop = NOW - 5 * DAY
    after_both = NOW - DAY
    new = {"n": 5}

    def ledger(*_a, **_k):
        event = {"type": "declaration_registered", "timestamp": fifth}
        return {f"c{i}": {"event_history": [event]} for i in range(new["n"])}

    monkeypatch.setattr(capabilities, "load_declared", ledger)
    hub = _Hub()
    hub.logs = {70: CAUGHT}
    hub.files = {70: ["src/capabilities.py"]}
    hub.run_created = {70: _iso(after_both)}
    hub.pulls = {
        7: {"number": 7, "state": "open", "created_at": _iso(after_both - 60), "merged_at": None}
    }
    admission_catches.scan(hub, now=NOW)
    read = admission_catches.reading

    # Five registrations and an open PR first rejected after both cutoffs must retire the gate.
    assert read(now=NOW, stop=stop)["state"] == "fail"
    assert read(now=NOW)["state"] == "fail"

    # Even once fixed/merged or withdrawn/closed, a catch after the cutoff cannot pass.
    hub.pulls[7]["merged_at"] = _iso(NOW)
    admission_catches.scan(hub, now=NOW)
    assert read(now=NOW, stop=stop)["state"] == "fail"
    assert read(now=NOW)["state"] == "fail"
    new["n"] = 4
    assert read(now=NOW, stop=stop)["state"] == "fail"

    # A rejection at the exact cutoff second is not before the cutoff.
    hub.logs = {71: CAUGHT}
    hub.files = {71: ["src/capabilities.py"]}
    hub.run_created = {71: _iso(fifth)}
    hub.pulls[7] = {
        "number": 7,
        "state": "closed",
        "created_at": _iso(fifth - 60),
        "merged_at": None,
    }
    new["n"] = 5
    admission_catches.scan(hub, now=NOW)
    assert read(now=NOW, stop=stop)["state"] == "fail"


def test_open_pre_cutoff_catch_waits_until_fixed_or_withdrawn_and_retires_at_stop(
    kept, monkeypatch
):
    fifth = NOW - 5 * DAY
    before_fifth = NOW - 10 * DAY
    new = {"n": 4}

    def ledger(*_a, **_k):
        event = {"type": "declaration_registered", "timestamp": fifth}
        return {f"c{i}": {"event_history": [event]} for i in range(new["n"])}

    monkeypatch.setattr(capabilities, "load_declared", ledger)
    hub = _Hub()
    hub.logs = {70: CAUGHT}
    hub.files = {70: ["src/capabilities.py"]}
    hub.run_created = {70: _iso(before_fifth)}
    hub.pulls = {
        7: {"number": 7, "state": "open", "created_at": _iso(before_fifth - 60), "merged_at": None}
    }
    admission_catches.scan(hub, now=NOW)
    read = admission_catches.reading

    # Still open before cutoffs: waiting, not pass.
    assert read(now=NOW, stop=NOW + DAY)["state"] == "waiting"
    # Five capabilities registered, stop not reached: still waiting for the pre-cutoff PR to settle.
    new["n"] = 5
    assert read(now=NOW, stop=NOW + DAY)["state"] == "waiting"
    # Stop reached, but last scan was before the stop: unmeasured until PR state is refreshed.
    assert read(now=NOW + 2 * DAY, stop=NOW + DAY)["state"] == "unmeasured"
    # Stop reached and scanned after stop while still open: retires.
    assert read(now=NOW, stop=NOW - DAY)["state"] == "fail"

    # Withdrawing (closing) the pre-cutoff PR settles the catch and passes.
    hub.pulls[7]["state"] = "closed"
    admission_catches.scan(hub, now=NOW)
    assert read(now=NOW, stop=NOW - DAY)["state"] == "pass"

    # A PR first rejected before the cutoff and again after still counts; editing the gate disqualifies it.
    hub.logs[71] = CAUGHT
    hub.files[71] = ["src/capabilities.py"]
    hub.run_created[71] = _iso(NOW - DAY)
    admission_catches.scan(hub, now=NOW)
    assert read(now=NOW, stop=NOW - DAY)["state"] == "pass"
    hub.logs[72] = CAUGHT
    hub.files[72] = ["src/capabilities.py", "src/capability_admission.py"]
    hub.run_created[72] = _iso(before_fifth + 60)
    admission_catches.scan(hub, now=NOW)
    assert read(now=NOW, stop=NOW - DAY)["state"] == "fail"


def test_unknown_catch_timestamp_is_unmeasured_and_gate_edit_on_other_run_disqualifies(
    kept, monkeypatch
):
    fifth = NOW - 5 * DAY
    before_fifth = NOW - 10 * DAY

    def ledger(*_a, **_k):
        event = {"type": "declaration_registered", "timestamp": fifth}
        return {f"c{i}": {"event_history": [event]} for i in range(5)}

    monkeypatch.setattr(capabilities, "load_declared", ledger)
    # A recorded catch with an unparseable timestamp must leave the reading unmeasured, never fail.
    kept.write_text(
        json.dumps(
            {
                "scanned_at": NOW,
                "pending": {},
                "runs": {
                    "70": {
                        "failed_on_gate": True,
                        "gate_edited": False,
                        "pr": 7,
                        "state": "MERGED",
                        "created_at": "not-a-timestamp",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert admission_catches.reading(now=NOW)["state"] == "unmeasured"

    # A PR that edited the gate on a separate red run (without touching capabilities.py) is
    # disqualified even if an earlier red run on the same PR touched capabilities.py before cutoff.
    kept.write_text(
        json.dumps(
            {
                "scanned_at": NOW,
                "pending": {},
                "runs": {
                    "70": {
                        "failed_on_gate": True,
                        "gate_edited": False,
                        "pr": 7,
                        "state": "MERGED",
                        "created_at": _iso(before_fifth),
                    },
                    "71": {
                        "failed_on_gate": False,
                        "gate_edited": True,
                        "pr": 7,
                        "state": "MERGED",
                        "created_at": _iso(before_fifth + 60),
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    assert admission_catches.reading(now=NOW)["state"] == "fail"


def test_post_cutoff_preflight_and_post_cutoff_unread_do_not_override_cutoff(kept, monkeypatch):
    import capability_admission

    fifth = NOW - 5 * DAY

    def ledger(*_a, **_k):
        event = {"type": "declaration_registered", "timestamp": fifth}
        return {f"c{i}": {"event_history": [event]} for i in range(5)}

    monkeypatch.setattr(capabilities, "load_declared", ledger)
    hub = _Hub()
    hub.logs = {70: None}
    hub.run_created = {70: _iso(fifth + DAY)}
    admission_catches.scan(hub, now=NOW)
    # A post-cutoff preflight catch cannot pass.
    assert (
        capability_admission.record_preflight_run(
            {"capability_id": "late", "declarable_missing": ["kill_switch"]}, now=fifth + 10
        )
        is None
    )
    assert (
        capability_admission.record_preflight_run(
            {"capability_id": "late", "declarable_missing": []}, now=fifth + 20
        )
        is None
    )
    # Neither the post-cutoff preflight nor the post-cutoff unread run prevents retirement.
    assert admission_catches.reading(now=NOW)["state"] == "fail"

    # A pre-cutoff preflight catch passes.
    assert (
        capability_admission.record_preflight_run(
            {"capability_id": "early", "declarable_missing": ["kill_switch"]}, now=fifth - 20
        )
        is None
    )
    assert (
        capability_admission.record_preflight_run(
            {"capability_id": "early", "declarable_missing": []}, now=fifth - 10
        )
        is None
    )
    assert admission_catches.reading(now=NOW)["state"] == "pass"


def test_none_caught_needs_a_scan_after_the_test_ended(kept, monkeypatch):
    at = {"ts": NOW - 9}

    def ledger(*_a, **_k):
        event = {"type": "gate_registered", "timestamp": at["ts"]}
        return {f"c{i}": {"event_history": [event]} for i in range(5)}

    monkeypatch.setattr(capabilities, "load_declared", ledger)
    hub = _Hub()
    hub.logs = {}
    admission_catches.scan(hub, now=NOW)
    read = admission_catches.reading
    assert read(now=NOW + DAY)["state"] == "fail"
    at["ts"] = NOW  # the same second: the scan may have come first
    assert read(now=NOW + DAY)["state"] == "unmeasured"
    at["ts"] = NOW + 9  # the fifth arrived after the last scan, which may have missed a catch
    assert read(now=NOW + DAY)["state"] == "unmeasured"
    admission_catches.scan(hub, now=NOW + DAY)
    assert read(now=NOW + DAY)["state"] == "fail"
    at["ts"] = NOW - 9_999 * DAY
    assert read(now=NOW + 3 * DAY, stop=NOW + 2 * DAY)["state"] == "unmeasured"


def test_the_gates_row_counts_its_catches_and_reads_not_acted_on_without_one():
    def chain(catches):
        return monitor._admission_chain({"a", "b"}, ["a", "b"], [], catches)

    none = {"caught": 0, "completed": 0, "gate_edited": 2, "names": []}
    row = {"situation_count": 2, "offered": 2, "usable": 2, **chain(none)}
    assert monitor.first_break(row) == "not_acted_on"
    row.update(chain({**none, "caught": 2, "completed": 1, "names": ["#7", "x"]}))
    assert (row["acted_on"], row["outcome"], row["outcome_success"]) == (2, 2, 1)
    assert monitor.first_break(row) == "works" and "#7, x" in row["success_scope"]
    assert chain(None)["acted_on"] is None


def test_every_decided_test_has_a_probe_the_weekly_review_can_run():
    for probe in ("admission_catches", "campaign_batches", "monitor_improvements"):
        assert callable(renewal_conditions.PROBES[probe])
    assert callable(renewal_conditions.PROBES["guard_no_false_alarm"])
