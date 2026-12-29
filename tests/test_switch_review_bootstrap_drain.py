"""The redirect-apply bootstrap is a reviewed switch, and its idle row says what could drain it.

THE GAP (2026-10-02). orchestrate.sh has exported ORCH_REDIRECT_APPLY_BOOTSTRAP=1 by default since
2026-08-21, and its switch-on criterion sat in `capability_recurrence_check.SWITCH_ON_CRITERIA`. But
`switch_review.SWITCH_CAPABILITY`, the table the weekly review walks, never named it, so the review
never examined a switch that authorised nothing for 42 days: 759 metered judgements, every one
`wait`, the Stage-2 deficits pinned at 5 and 3. Two tables described one set of switches and nothing
held them together.

AND "ON, IDLE" READS AS PATIENCE. A gate must report its drainable quantity beside its blocking one,
because "ON, deficits 5/3, drainable 0" is a deadlock and "ON, idle" is not visibly one. So the
bootstrap's idle row carries `redirect_apply.status()`'s deficits and drainable count, read with
explicit inputs and read-only, while `switch_states()` stays what its docstring promises: local
reads, no gh, no heartbeat, and no Brain.

Every test reads a sandbox (a private ledger, corpus, stage-2 plan, report directory and claims
directory) behind tripwires that RECORD a gh call, a heartbeat or a Brain connection, because the
code under test swallows exceptions and a raising tripwire could be silenced.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import capabilities
import capability_propensity
import capability_recurrence_check as rc
import feedback
import redirect_apply
import redirect_shadow
import switch_review
import triage_shadow

FLAG = redirect_apply.BOOTSTRAP_FLAG
NOW = 1_800_000_000
DAY = 86400
# A keepalive lane exactly as the supervisor writes one: NO pid, and its own word that it stalled.
STALLED = {
    "target": "stranske/Fixture#1",
    "agent": "keepalive",
    "lane": "closer",
    "state": "stalled",
    "recommended_action": "inspect",
}
NOTHING_REACHED = {"gh": [], "heartbeat": [], "brain": []}


def _one_row(rows: list[dict], flag: str = FLAG) -> dict:
    matching = [row for row in rows if row["flag"] == flag]
    assert len(matching) == 1, rows
    return matching[0]


def _plan(path: Path, reports: list[dict], *, age_s: int = 3600) -> None:
    """A stage-2 plan in the shape keepalive_supervisor writes: one eligible plan per report."""
    plans = [
        {"target": rep["target"], "eligible": True, "report": rep, "acceptance_criteria": "AC"}
        for rep in reports
    ]
    payload = {"generated_at": NOW - age_s, "plans": plans}
    path.write_text(json.dumps(payload), encoding="utf-8")


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


def _save_ledger(path: Path, *, bootstrap_last_invocation: int) -> None:
    """A private ledger holding every reviewed switch's capability, the bootstrap's invocation set.

    The bootstrap's row is added by its OWN module's name, not taken from the map under test, so a
    map that lost the switch fails the tests' assertions rather than this fixture. Its invocation is
    recorded as an authorised apply's heartbeat records one, the event and the field it moves:
    the idle rule counts invocation events, never the field alone.
    """
    ids = set(switch_review.SWITCH_CAPABILITY.values()) | {redirect_apply.CAPABILITY_ID}
    rows = {c: capabilities._blank_capability(c) for c in sorted(ids)}
    row = rows[redirect_apply.CAPABILITY_ID]
    row["last_invocation"] = bootstrap_last_invocation
    row["event_history"] = [
        {"timestamp": bootstrap_last_invocation, "type": "invocation", "ref": STALLED["target"]}
    ]
    capabilities.save(rows, path)


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    corpus = tmp_path / "corpus.jsonl"
    plan = tmp_path / "stage2-plan.json"
    reports = tmp_path / "reports"
    reports.mkdir()
    # The bootstrap switch was retired on 2026-11-28 (capabilities.DECLARED_RETIREMENTS), after
    # which the review never raises it while OFF; tests/test_retire_redirect_decomposer.py pins that.
    # This suite still tests the switch-review machinery the switch exercises, so its row stays live.
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, redirect_apply.CAPABILITY_ID)
    ledger = tmp_path / "capabilities.json"
    # Idle exactly as the live row is: an old invocation, and nothing since.
    _save_ledger(ledger, bootstrap_last_invocation=NOW - 30 * DAY)
    for flag in switch_review.SWITCH_CAPABILITY:
        monkeypatch.delenv(flag, raising=False)
    monkeypatch.delenv("ORCH_CAPABILITY_HEARTBEATS", raising=False)
    monkeypatch.setenv("HANDOFF_DIR", str(tmp_path / "handoff"))  # claims: none held
    monkeypatch.setattr(
        switch_review,
        "_redirect_bootstrap_inputs",
        lambda: {"corpus_path": corpus, "plan_path": plan, "report_dir": reports},
    )
    reached: dict[str, list] = {"gh": [], "heartbeat": [], "brain": []}

    def gh(args, *, timeout_s=30):
        reached["gh"].append(args)
        return False, "", "unmeasured: this test has no network"

    def heartbeat(*args, **_kwargs):
        reached["heartbeat"].append(args)

    def brain(*_args, **_kwargs):
        reached["brain"].append("feedback._conn")
        raise AssertionError("the bootstrap's drain opened the Brain")

    monkeypatch.setattr(switch_review, "_GH_CALL_RUNNER", gh)
    monkeypatch.setattr(switch_review, "_capability_heartbeat", heartbeat)
    monkeypatch.setattr(feedback, "_conn", brain)
    return SimpleNamespace(
        root=tmp_path,
        corpus=corpus,
        plan=plan,
        reports=reports,
        ledger=ledger,
        reached=reached,
    )


def _idle_row(sandbox) -> dict:
    rows = switch_review.switch_states(now=NOW, env={FLAG: "1"}, path=sandbox.ledger)
    return _one_row(rows["on_but_idle"])


def test_the_criteria_table_and_the_review_map_name_the_same_switches():
    """The defect itself: a switch with a recorded switch-on criterion that nothing re-raises."""
    criteria, reviewed = set(rc.SWITCH_ON_CRITERIA), set(switch_review.SWITCH_CAPABILITY)
    assert not criteria - reviewed, (
        f"{sorted(criteria - reviewed)} carry a switch-on criterion that the weekly review never "
        "examines: map each in switch_review.SWITCH_CAPABILITY"
    )
    assert not reviewed - criteria, (
        f"{sorted(reviewed - criteria)} are reviewed with no recorded switch-on criterion: add one "
        "to capability_recurrence_check.SWITCH_ON_CRITERIA"
    )


def test_the_bootstrap_is_reviewed_under_the_names_its_own_module_declares():
    assert switch_review.SWITCH_CAPABILITY.get(FLAG) == redirect_apply.CAPABILITY_ID
    assert FLAG in switch_review.SWITCH_DRAIN


def test_an_idle_bootstrap_row_carries_its_deficits_beside_a_measured_zero(sandbox):
    _plan(sandbox.plan, [])
    before = _snapshot(sandbox.root)
    row = _idle_row(sandbox)
    drain = row["drain"]
    # A COUNT, asserted as one: 0 is the finding here, and a truthiness check would forbid it.
    assert drain["drainable"] is not None and drain["drainable"] == 0, drain
    assert (drain["current_candidates"], drain["population"]) == (0, "current"), drain
    gate = drain["gate"]
    assert (gate["synced_needed"], gate["disagreements_needed"]) == (10, 3), gate
    assert gate["bootstrap_needed"] is True, gate
    summary = drain["summary"]
    assert "Stage-2 deficits 10/3" in summary and "drainable 0 of 0" in summary, summary
    assert "deadlock" in summary, summary
    assert drain["inputs"] == {
        "corpus_path": str(sandbox.corpus),
        "plan_path": str(sandbox.plan),
        "report_dir": str(sandbox.reports),
    }, drain["inputs"]
    # Read-only and cheap: nothing written in the sandbox, no gh, no heartbeat, no Brain.
    assert _snapshot(sandbox.root) == before
    assert sandbox.reached == NOTHING_REACHED, sandbox.reached


def test_a_current_candidate_that_passes_the_free_screen_is_counted(sandbox):
    """A positive count: the number is read from the screen, not assumed to be zero."""
    _plan(sandbox.plan, [STALLED])
    drain = _idle_row(sandbox)["drain"]
    assert (drain["drainable"], drain["current_candidates"]) == (1, 1), drain
    assert "drainable 1 of 1" in drain["summary"], drain["summary"]
    assert "deadlock" not in drain["summary"], drain["summary"]
    assert sandbox.reached == NOTHING_REACHED, sandbox.reached
    # The sentence points the reader somewhere, and that place must name what it counts. Text-mode
    # `--screen` prints only the candidates that FAIL the screen; the JSON form lists every one.
    assert "`redirect_apply.py --screen --json`" in drain["summary"], drain["summary"]
    listed = redirect_apply.screen_candidates(
        report_dir=sandbox.reports, plan_path=sandbox.plan, corpus_path=sandbox.corpus, now=NOW
    )["candidates"]
    assert [c["target"] for c in listed if c["passes_screen"]] == [STALLED["target"]], listed


def test_an_unknown_population_is_never_a_zero(sandbox):
    # No plan at all: the population is unknown, and the reason names the file that was missing.
    drain = _idle_row(sandbox)["drain"]
    assert drain["drainable"] is None and drain["population"] == "missing", drain
    assert str(sandbox.plan) in drain["reason"], drain["reason"]
    assert "drainable UNKNOWN" in drain["summary"], drain["summary"]
    assert "drainable 0" not in drain["summary"], drain["summary"]
    # A plan older than its step allows is no population either, however many candidates it holds.
    _plan(sandbox.plan, [STALLED], age_s=10 * DAY)
    stale = _idle_row(sandbox)["drain"]
    assert stale["drainable"] is None and stale["population"] == "stale", stale
    assert "drainable UNKNOWN" in stale["summary"], stale["summary"]


def test_a_closed_gate_reads_finished_through_the_real_status(sandbox):
    """The DRAINED state, reached from a real input rather than only from the formatter: ten
    synced role outcomes, three of them disagreements, which is exactly what closes the gate."""
    events = []
    for i in range(redirect_shadow.LINKED_OUTCOME_TARGET):
        role_run = f"role:redirect:codex:{i}"
        events.append(
            {
                "kind": "redirect_proposal",
                "role_run_id": role_run,
                "target": f"o/r#{i}",
                "valid_proposal": True,
                "disagreement": i < redirect_shadow.DISAGREEMENT_OUTCOME_TARGET,
                # Stage-2 credit needs the applied plan, not the raw proposal flag.
                "baseline_action": "redirect",
                "baseline_agent": "codex",
                "plan": {
                    "action": "redirect",
                    "next_agent": (
                        "cursor" if i < redirect_shadow.DISAGREEMENT_OUTCOME_TARGET else "codex"
                    ),
                },
            }
        )
        events.append(
            {
                "kind": "redirect_outcome_link",
                "role_run_id": role_run,
                "accepted": True,
                "link_result": {"synced": True},
            }
        )
    sandbox.corpus.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    _plan(sandbox.plan, [STALLED])
    drain = _idle_row(sandbox)["drain"]
    assert drain["gate"]["bootstrap_needed"] is False, drain["gate"]
    assert drain["summary"].startswith("FINISHED"), drain["summary"]
    assert "the switch can go off" in drain["summary"], drain["summary"]
    assert "deadlock" not in drain["summary"] and "UNKNOWN" not in drain["summary"]


def test_a_failed_read_still_raises_the_row_and_says_unmeasured(sandbox, monkeypatch):
    """Fail toward motion: the switch is ON and idle whatever the drain read did."""

    def unreadable(*_args, **_kwargs):
        raise OSError("corpus unreadable")

    monkeypatch.setattr(redirect_apply, "status", unreadable)
    row = _idle_row(sandbox)
    assert row["state"] == "on", row
    drain = row["drain"]
    assert drain["drainable"] is None and drain["population"] == "unmeasured", drain
    assert drain["summary"].startswith("drain UNMEASURED — redirect_apply.status raised OSError")


def test_the_drain_is_read_only_for_a_switch_already_on_and_idle(sandbox, monkeypatch):
    """A consumer whose environment holds the switch off, or whose switch fired recently, pays
    nothing: the reader is consulted for an ON-and-idle row and for nothing else."""
    reads: list = []

    def counting_reader(env, *, now):
        reads.append(dict(env))
        return {"summary": "counted"}

    monkeypatch.setitem(switch_review.SWITCH_DRAIN, FLAG, counting_reader)
    for held_off in ({}, {FLAG: "0"}):
        rows = switch_review.switch_states(now=NOW, env=held_off, path=sandbox.ledger)
        assert FLAG in {r["flag"] for r in rows["held_off"]}, rows
    assert reads == [], "the drain was read for a switch that is OFF"

    _save_ledger(sandbox.ledger, bootstrap_last_invocation=NOW - DAY)
    rows = switch_review.switch_states(now=NOW, env={FLAG: "1"}, path=sandbox.ledger)
    assert FLAG not in {r["flag"] for r in rows["on_but_idle"]}, rows
    assert reads == [], "the drain was read for a switch that fired within the window"

    _save_ledger(sandbox.ledger, bootstrap_last_invocation=NOW - 30 * DAY)
    assert _idle_row(sandbox)["drain"] == {"summary": "counted"}
    assert len(reads) == 1, reads


def test_a_consult_trial_does_not_hide_the_bootstraps_drain(sandbox, monkeypatch):
    """The live hazard: a rail-exercise round triggers the bootstrap as a consult trial. Read
    through the `last_invocation` field, that made the switch read active for a week, and its row,
    the only place the gate's drain is shown, vanished. The trial is named instead."""
    _plan(sandbox.plan, [])
    with monkeypatch.context() as clock:
        clock.setattr(capabilities, "_now", lambda: NOW - DAY)
        experiment = capability_propensity.ADVICE_REF_PREFIX + "0123456789ab"
        assert capability_propensity.record_trigger(
            redirect_apply.CAPABILITY_ID, experiment, path=sandbox.ledger
        )
    row = capabilities.load(sandbox.ledger, create=False)[redirect_apply.CAPABILITY_ID]
    assert row["last_invocation"] == NOW - DAY, "the trial must move the field the old rule read"

    rows = switch_review.switch_states(now=NOW, env={FLAG: "1"}, path=sandbox.ledger)
    idle = [r for r in rows["on_but_idle"] if r["flag"] == FLAG]
    assert idle, "a consult trial hid the bootstrap's idle row and the drain it carries"
    assert idle[0]["drain"]["drainable"] == 0, idle[0]["drain"]
    assert (idle[0]["idle_days"], idle[0]["trials_excluded"]) == (30.0, 1), idle[0]
    assert sandbox.reached == NOTHING_REACHED, sandbox.reached


def test_the_question_carries_the_pair_and_keeps_the_conservative_default(sandbox, monkeypatch):
    """The owner question, if one is ever raised, is answerable at a glance and asks nothing of
    silence: it auto-ratifies to the current position after the same seven days as every other."""
    _plan(sandbox.plan, [])
    rows = switch_review.switch_states(now=NOW, env={FLAG: "1"}, path=sandbox.ledger)
    recorded: list = []

    def record(question, default, **kwargs):
        recorded.append({"question": question, "default": default, **kwargs})
        return {"deduped": False}

    monkeypatch.setattr(feedback, "record_owner_question", record)
    out = switch_review.raise_questions(
        {"held_off": [], "on_but_idle": rows["on_but_idle"]}, dry_run=False
    )
    assert out["raised"] == [FLAG] and not out["errors"], out
    (asked,) = recorded
    assert _one_row(rows["on_but_idle"])["drain"]["summary"] in asked["question"], asked
    assert asked["default"] == "keep the current position; re-ask in a week", asked
    assert asked["expires_days"] == switch_review.QUESTION_EXPIRY_DAYS, asked
    assert asked["target"] == f"switch:{FLAG}", asked


def test_review_declares_its_switches_so_a_map_edit_rebaselines(sandbox, monkeypatch):
    """Adding a switch makes the next sweep list a new row because the MAP changed. Graded as a
    finding, that edit would mint a 'useful' verdict for switch-review; declared, it re-baselines.
    """
    monkeypatch.setattr(switch_review, "stale_runners", lambda **_k: [])
    monkeypatch.setattr(switch_review, "mirror_drift", lambda **_k: {"status": "ok"})
    monkeypatch.setattr(switch_review, "_exploration_gate", lambda: {"suspect": False})
    _plan(sandbox.plan, [])
    rep = switch_review.review(now=NOW, env={FLAG: "1"}, path=sandbox.ledger)
    population = capability_propensity.declared_population(rep)
    assert population == {
        "switches": sorted(switch_review.SWITCH_CAPABILITY),
        "idle_evidence": switch_review.IDLE_EVIDENCE,
    }, population
    assert FLAG in population["switches"], population
    findings = capability_propensity.project_findings("switch-review", rep)
    # The row is graded by identity alone, so the drain's numbers can never mint a verdict by moving.
    assert findings is not None, rep
    assert findings["on_but_idle"] == [f"flag={FLAG!r}|state='on'"], findings
    # An observation recorded before the report declared its population cannot be compared with it.
    prior = {
        "projection": capability_propensity._projection_signature("switch-review"),
        "findings": findings,
    }
    drift = capability_propensity._projection_drift("switch-review", prior, findings, population)
    assert drift and "declared finding population changed" in drift, drift
    # ...and once recorded, an unchanged map is comparable again, so real state changes still grade.
    settled = {**prior, "population": population}
    assert (
        capability_propensity._projection_drift("switch-review", settled, findings, population)
        is None
    )


# Four of the 129 checks `gh pr view 2190 -R stranske/trip-planner --json statusCheckRollup` returned on
# 2026-12-28, one of each kind; links and end times left out.
REAL_CHECKS = [
    {
        "__typename": "CheckRun",
        "conclusion": "SUCCESS",
        "name": "Evaluate keepalive loop",
        "startedAt": "2026-12-28T20:16:48Z",
        "status": "COMPLETED",
        "workflowName": "Agents Gate Followups",
    },
    {
        "__typename": "CheckRun",
        "conclusion": "SKIPPED",
        "name": "check",
        "startedAt": "2026-12-28T20:02:22Z",
        "status": "COMPLETED",
        "workflowName": "Agents Verifier",
    },
    {
        "__typename": "CheckRun",
        "conclusion": "NEUTRAL",
        "name": "Header rules - stranske-trip-planner",
        "startedAt": "2026-12-28T20:02:23Z",
        "status": "COMPLETED",
        "workflowName": "",
    },
    {
        "__typename": "StatusContext",
        "context": "Gate / gate",
        "startedAt": "2026-12-28T20:32:34Z",
        "state": "SUCCESS",
    },
]
CANARY = "sync/workflows-candidate"
ALL_KINDS_OPEN = {"number": 2190, "headRefName": CANARY, "createdAt": "2026-12-28T05:14:12Z"}


def _with(**changed) -> list[dict]:
    """The real reply with its successful check run changed."""
    return [{**REAL_CHECKS[0], **changed}, *REAL_CHECKS[1:]]


def test_a_real_reply_with_green_checks_reads_green():
    assert switch_review._checks_all_green(REAL_CHECKS) is True


def test_one_failed_check_reads_not_green():
    assert switch_review._checks_all_green(_with(conclusion="FAILURE")) is False
    assert switch_review._checks_all_green(_with(status="IN_PROGRESS", conclusion="")) is False
    failed_status = [*REAL_CHECKS[:-1], {**REAL_CHECKS[-1], "state": "FAILURE"}]
    assert switch_review._checks_all_green(failed_status) is False


def test_the_newest_run_of_a_check_counts():
    old = {**REAL_CHECKS[0], "conclusion": "FAILURE", "startedAt": "2026-12-28T01:00:00Z"}
    assert switch_review._checks_all_green([*REAL_CHECKS, old]) is True
    queued = {**REAL_CHECKS[0], "status": "QUEUED", "conclusion": "", "startedAt": None}
    assert switch_review._checks_all_green([queued, *REAL_CHECKS]) is False


def _leg(run: int, at: str, conclusion: str) -> dict:
    url = f"https://github.com/stranske/trip-planner/actions/runs/{run}/job/{run}{at[-3:-1]}"
    return {**REAL_CHECKS[0], "conclusion": conclusion, "startedAt": at, "detailsUrl": url}


def test_checks_that_share_a_name_all_count():
    first, later = "2026-12-28T20:00:00Z", "2026-12-28T20:00:07Z"
    # Two legs of one matrix run: the later one does not replace the failed one.
    legs = [_leg(1, first, "FAILURE"), _leg(1, later, "SUCCESS")]
    assert switch_review._checks_all_green(legs) is False
    # A new run of the same check does.
    rerun = [_leg(1, first, "FAILURE"), _leg(2, later, "SUCCESS")]
    assert switch_review._checks_all_green(rerun) is True
    # Started together, nothing says which one is the rerun.
    tied = [_leg(1, first, "FAILURE"), _leg(2, first, "SUCCESS")]
    assert switch_review._checks_all_green(tied) is False
    no_run = [{k: v for k, v in row.items() if k != "detailsUrl"} for row in tied]
    assert switch_review._checks_all_green(no_run) is False


def test_a_failed_total_without_checks_reads_not_green():
    for contexts in ([], None, ["row"]):
        reply = {"state": "FAILURE", "contexts": contexts}
        assert switch_review._checks_all_green(reply) is False
        assert switch_review._checks_all_green({**reply, "state": "new word"}) is None


@pytest.mark.parametrize(
    "reply",
    [
        None,
        [],
        {},
        "SUCCESS",
        ["row"],
        [{"name": "gate"}],
        [{"name": "gate", "status": None, "conclusion": None}],
        [{"name": "gate", "status": "new word", "conclusion": None}],
    ],
)
def test_a_reply_that_cannot_say_reads_unknown(reply):
    assert switch_review._checks_all_green(reply) is None


def _canaries(listed: list[dict], full=None) -> tuple[dict, list]:
    """The open sync pull request of one repository: (what the page reads, single reads made)."""
    views: list = []

    def gh(args, **_k):
        if args[:2] == ["pr", "list"]:
            row = {**ALL_KINDS_OPEN, "isDraft": False, "statusCheckRollup": listed}
            return True, json.dumps([row]), ""
        if args[:2] == ["pr", "view"]:
            views.append(args)
            return (full is not None), json.dumps({"statusCheckRollup": full}), ""
        threads = {"reviewThreads": {"nodes": []}}
        return True, json.dumps({"data": {"repository": {"pullRequest": threads}}}), ""

    got = switch_review._open_canaries(
        now=NOW, gh_fn=gh, repos_fn=lambda: ["stranske/trip-planner"]
    )
    return got, views


def test_a_list_cut_at_its_limit_is_read_in_full():
    """`gh pr list` ends at 100 checks; a failure behind them would read as green."""
    cut = [{**REAL_CHECKS[0], "name": f"job {n}"} for n in range(switch_review.PR_LIST_CHECKS_MAX)]
    failed = {**REAL_CHECKS[0], "name": "job 100", "conclusion": "FAILURE"}
    for full, green in ((cut + [failed], False), (cut + REAL_CHECKS, True), (None, None)):
        got, views = _canaries(cut, full)
        assert got["open"][0]["checks_green"] is green and len(views) == 1
    assert _canaries(REAL_CHECKS)[1] == [], "a short list is complete"


@pytest.mark.parametrize(
    ("listed", "ready", "unknown", "mark"),
    [
        (REAL_CHECKS, 1, 0, "True"),
        (_with(conclusion="FAILURE"), 0, 0, "False"),
        ([], 0, 1, "unknown"),
    ],
)
def test_the_page_counts_unknown_apart_from_not_green(listed, ready, unknown, mark, monkeypatch):
    # Two lines of the page read the machine's own records; they are not what is tested.
    monkeypatch.setattr(triage_shadow, "summary_line", lambda: "")
    monkeypatch.setattr(switch_review, "comparative_routing_line", lambda _rep: "")
    got, _views = _canaries(listed)
    assert (got["open_count"], got["drainable_count"]) == (1, ready)
    empty: dict = dict.fromkeys(("held_off", "on_but_idle", "unconditioned"), [])
    page = switch_review.format_report(
        {**empty, "review_days": 7, "raise_count": 0, "fleet_gates": {"canaries": got}}
    )
    assert f"open=1 drainable={ready} checks unknown={unknown} " in page
    assert f"checks_green={mark} " in page
