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


# ---------------------------------------------------------------- value-chain-monitor


def _files(*paths, more=False):
    return {"nodes": [{"path": p} for p in paths], "pageInfo": {"hasNextPage": more}}


def test_a_change_to_the_count_is_not_a_change_to_the_capability():
    changed = monitor.changed_capability
    assert changed(_files("src/dispatcher.py", "tests/test_dispatcher.py")) is True
    assert changed(_files("src/router.py", "src/value_chain_monitor.py")) is False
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
    assert monitor.tested_as_one(["redirect-plan", "redirect-policy", "z"]) == [
        "redirect-plan",
        "z",
    ]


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


def _batch(name="b", ours=1.0, usual=2.0, repairs=(0, 0), dispatched=2, complete=True):
    def arm(hours, fixes, **extra):
        return {"median_hours_to_close": hours, "repairs": fixes, "issues": 3, **extra}

    return {
        "campaign_id": name,
        "complete": complete,
        "arms": {
            "range": arm(ours, repairs[0], dispatched=dispatched),
            "usual": arm(usual, repairs[1]),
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
        (_batch(usual=None), "unread"),
        (_batch(ours=9.0, dispatched=0), "never_launched"),
    ],
)
def test_a_batch_is_met_only_when_faster_with_no_more_repairs(batch, verdict):
    assert campaign_trial.batch_verdict(batch)[0] == verdict


def test_three_batches_in_a_row_or_the_recipe_retires():
    def read(*verdicts, now=NOW):
        rows = [{"verdict": v, "line": str(i)} for i, v in enumerate(verdicts)]
        return campaign_trial.bar_reading(rows, now=now)["state"]

    stop = campaign_trial._ts(campaign_trial.STOP_RULE + "T00:00:00")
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


def test_a_retirement_by_decision_ends_the_trial(monkeypatch):
    monkeypatch.delenv(campaign_trial.ENV_FLAG, raising=False)
    row = {"status": "generated", "event_history": []}
    monkeypatch.setattr(capabilities, "load_declared", lambda *_a, **_k: {"codemod-campaign": row})
    assert campaign_trial.retired() is False
    row["status"] = "retired"
    assert campaign_trial.retired() is True and campaign_trial.enabled() is False


# ---------------------------------------------------------------- capability-admission-gate


class _Hub:
    """GitHub as the scan reads it: one PR, its red runs, their failing jobs and logs."""

    def __init__(self):
        self.pulls = [self.pull(7, "OPEN", "src/capabilities.py")]
        self.logs = {
            70: "FAILED tests/test_capability_admission.py::" + admission_catches.GATE_TESTS[0]
        }
        self.asked: list[list[str]] = []

    @staticmethod
    def pull(number, state, *paths):
        return {
            "number": number,
            "state": state,
            "headRefName": f"b{number}",
            "files": _files(*paths),
        }

    def __call__(self, args):
        self.asked.append(args)
        text = " ".join(args)
        if "graphql" in text:
            page = {
                "issueCount": len(self.pulls),
                "nodes": self.pulls,
                "pageInfo": {"hasNextPage": False},
            }
            return True, json.dumps({"data": {"search": page}}), ""
        if text.endswith("/logs"):
            log = self.logs[int(text.split("/jobs/")[1].split("/")[0])]
            return log is not None, log or "", "gone"
        if "/jobs?" in text:
            run = int(text.split("/runs/")[1].split("/")[0])
            return (
                True,
                json.dumps({"total_count": 1, "jobs": [{"id": run, "conclusion": "failure"}]}),
                "",
            )
        branch = next(a for a in args if a.startswith("branch="))[len("branch=b") :]
        runs = [{"id": run} for run in self.logs if str(run).startswith(branch)]
        return True, json.dumps({"workflow_runs": runs}), ""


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
    hub.pulls = [hub.pull(7, "MERGED", "src/capabilities.py")]
    hub.logs = {}  # the log has expired; the answer was kept
    admission_catches.scan(hub, now=NOW + DAY)
    assert _caught() == (1, 1, 0, 0)


def test_a_stamp_from_the_future_does_not_end_the_search(kept):
    hub = _Hub()
    admission_catches.scan(hub, now=NOW + 99 * DAY)
    admission_catches.scan(hub, now=NOW)
    asked = [a[-1] for a in hub.asked if "graphql" in a][-1]
    assert "updated:>=2026-12-25" in asked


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
    hub.pulls, hub.logs[70] = [], log
    admission_catches.scan(hub, now=NOW + DAY)
    assert _caught() == (1, 0, 0, 0)


def test_other_failures_and_changes_to_the_gate_itself_are_not_catches(kept):
    hub = _Hub()
    hub.logs = {70: "FAILED tests/test_capability_admission.py::test_waivers_are_bounded"}
    hub.pulls.append(hub.pull(8, "MERGED", "src/router.py"))
    hub.pulls.append(hub.pull(9, "MERGED", "src/capabilities.py", "src/capability_admission.py"))
    hub.logs[90] = _Hub().logs[70]
    hub.logs[80] = _Hub().logs[70]
    admission_catches.scan(hub, now=NOW)
    assert _caught() == (0, 0, 1, 0)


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
    assert read(now=NOW, stop=NOW)["state"] == "fail"
    new["n"] = 5
    assert read(now=NOW)["state"] == "fail"
    hub.logs = {71: None}
    admission_catches.scan(hub, now=NOW)
    assert read(now=NOW)["state"] == "unmeasured"  # an unread red run could be the catch
    hub.logs = {71: _Hub().logs[70]}
    admission_catches.scan(hub, now=NOW)
    assert read(now=NOW)["state"] == "pass"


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
