"""A closer-judge review run is graded by what became of the merge it judged (P3 part B).

THE DEFECT (measured 2026-11-27 on the live Brain). 2,017 `review` runs since 2026-11-10, 34 with an
outcome, none of them about the work. The closer's judge (838 of those runs) decides whether an issue
whose PR merged under a non-PASS verifier may close; the decision and the PR were kept only in the
closer's ledger row, dropped when the target completes, before the merge is swept.

THE RULE. Each ledger judgement is copied into `review_decisions` (run id, decision, `repo#issue`,
`repo#pr` from the ledger KEY). A `close` decision takes the durability the sweep gave the merge of
that PR: durable is PASS, a failed merge is FAIL, an unjudgeable merge is excluded from learning, a
pending one waits. Other decisions have no rule yet and are never graded.

The rows here are written by the production writers (`feedback.record_run` / `record_outcome`)."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from collections import Counter
from pathlib import Path

import pytest

import feedback
import review_outcomes as ro

SUBJECT = "stranske/Workflows#10"
PR = 11


@pytest.fixture
def brain(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(feedback, "_capability_daily_heartbeat", lambda *a, **k: None)
    state = tmp_path / "closer-core"
    (state / "targets").mkdir(parents=True)
    monkeypatch.setenv("CLOSER_CORE_STATE", str(state))
    opener = tmp_path / "opener-core"
    (opener / "targets").mkdir(parents=True)
    monkeypatch.setenv("OPENER_CORE_STATE", str(opener))
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(ro, "_log_dir", lambda: tmp_path / "logs")
    return state


def judge_run(run_id, agent="gemini", subject=SUBJECT, task_type="review", ts=None):
    feedback.record_run(
        run_id,
        "offload:" + str(ro.closer_state() / "scratch"),
        task_type,
        agent,
        mode="offload",
        routing_metadata={"subject_id": subject, "subject_source": "caller"},
    )
    if ts is not None:
        with feedback._conn() as c:
            c.execute("UPDATE runs SET ts=? WHERE run_id=?", (ts, run_id))


def ledger(state, run_id, decision, *, key=f"{SUBJECT}@{PR}", name="t"):
    row = {
        "key": key,
        "judgement": {
            "at": 1795000000.5,
            "key": "x",
            "strong": False,
            "result": {"decision": decision, "run_id": run_id, "provider": "gemini"},
        },
    }
    (state / "targets" / f"{name}.json").write_text(json.dumps(row))


def merge(durability, *, pr=PR, merged=1, agent="codex"):
    run_id = f"keepalive:stranske/Workflows#{pr}:{agent}"
    feedback.record_run(
        run_id, f"stranske/Workflows#{pr}", "implement", agent, pr_number=pr, source="keepalive"
    )
    feedback.record_outcome(
        run_id, adjudicated_verdict="PASS", merged=merged, durability=durability
    )


def outcome(run_id):
    with feedback._conn() as c:
        return c.execute(
            "SELECT adjudicated_verdict, durability, failure_class, notes FROM outcomes WHERE run_id=?",
            (run_id,),
        ).fetchone()


def no_rule(run_id):
    """The reason of this module's NO_OUTCOME_RULE row for `run_id` (2026-12-16), else None."""
    row = outcome(run_id)
    if row is None or row[2] != feedback.NO_OUTCOME_RULE:
        return None
    assert row[:2] == (None, feedback.DURABILITY_UNJUDGEABLE), row
    return row[3].split(": ", 1)[1].split(" on ", 1)[0]


def test_no_lane_file_is_read_inside_a_write_transaction(brain, monkeypatch):
    """Lane file reads must not run inside a Brain `with feedback._conn()` (issue #2085).

    On each lane-file read during a connection, a second connection runs BEGIN IMMEDIATE and
    commits a probe row; any such read appends the active phase to `lane_reads_under_lock`. A
    deliberate break (loading judgements inside `ingest`'s connection) yields
    `['ingest', 'ingest']` here."""
    judge_run("offload:gemini:seatbelt-a")
    judge_run("offload:gemini:seatbelt-b")
    ledger(brain, "offload:gemini:seatbelt-a", "close", name="seatbelt_a")
    ledger(brain, "offload:gemini:seatbelt-b", "close", name="seatbelt_b")
    merge("durable")
    rounds(
        brain,
        (
            "2026-11-27T10:00:00Z",
            [closer_item("close", run_id="offload:gemini:seatbelt-a")],
        ),
    )

    opener = ro.opener_state()
    in_conn = threading.local()
    phase = threading.local()
    lane_reads_under_lock: list[str | None] = []
    orig_read_text = Path.read_text

    def lane_file(path: Path) -> bool:
        try:
            resolved = path.resolve()
        except OSError:
            return False
        if resolved.parent == (brain / "targets").resolve() and resolved.suffix == ".json":
            return True
        if resolved.name == "rounds.jsonl" and resolved.parent in {
            brain.resolve(),
            opener.resolve(),
        }:
            return True
        return resolved.name == ro.HOSTED_ROUNDS and resolved.parent in {
            brain.resolve(),
            opener.resolve(),
        }

    def parallel_write():
        with sqlite3.connect(str(feedback.DB_PATH), timeout=1.0) as probe:
            probe.execute("BEGIN IMMEDIATE")
            probe.execute("CREATE TABLE IF NOT EXISTS _lane_file_seatbelt_probe (x INTEGER)")
            probe.execute("INSERT INTO _lane_file_seatbelt_probe VALUES (1)")
            probe.commit()
        if getattr(in_conn, "value", False):
            lane_reads_under_lock.append(getattr(phase, "name", None))

    def read_text(self, *args, **kwargs):
        if lane_file(self):
            parallel_write()
        return orig_read_text(self, *args, **kwargs)

    real_conn = feedback._conn

    @contextlib.contextmanager
    def tracking_conn(**kw):
        in_conn.value = True
        try:
            with real_conn(**kw) as c:
                yield c
        finally:
            in_conn.value = False

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(feedback, "_conn", tracking_conn)

    def run_while(phase_name: str, fn):
        phase.name = phase_name
        try:
            return fn()
        finally:
            phase.name = None

    assert run_while("ingest", ro.ingest)["recorded"] == 2
    assert run_while("label", ro.label)["graded"] == 2
    assert lane_reads_under_lock == []


def test_issue_2085_ingest_and_label_fixture_counts_unchanged(brain):
    """Acceptance lock-in: prefetching lane files must not change ingest/label counters."""
    judge_run("offload:gemini:1")
    ledger(brain, "offload:gemini:1", "close")
    merge("durable")
    assert ro.ingest() == Counter({"recorded": 1})
    assert ro.label()["graded"] == 1


def test_close_on_a_durable_merge_is_a_pass(brain):
    judge_run("offload:gemini:1")
    ledger(brain, "offload:gemini:1", "close")
    merge("durable")
    out = ro.run()
    assert out["ingest"]["recorded"] == 1
    assert out["label"]["graded"] == 1
    verdict, durability, fclass, notes = outcome("offload:gemini:1")
    assert (verdict, durability, fclass) == ("PASS", "durable", None)
    assert notes.startswith(ro.NOTE_PREFIX) and "stranske/Workflows#11" in notes
    # The learner reads it as outcome evidence and as a success.
    assert feedback._has_outcome_evidence(durability, verdict, None, failure_class=fclass)
    assert feedback._is_success(durability, verdict, None)


@pytest.mark.parametrize("durability", sorted(ro.FAILED_MERGES))
def test_close_on_a_merge_that_failed_later_is_a_fail(brain, durability):
    judge_run("offload:codex:2", agent="codex")
    ledger(brain, "offload:codex:2", "close")
    merge(durability)
    ro.run()
    verdict, stored, fclass, _ = outcome("offload:codex:2")
    assert (verdict, stored, fclass) == ("FAIL", durability, None)
    assert not feedback._is_success(stored, verdict, None)


def test_a_pending_merge_waits_and_then_grades(brain):
    judge_run("offload:gemini:3")
    ledger(brain, "offload:gemini:3", "close")
    merge("pending")
    assert ro.run()["label"]["pending"] == 1
    assert outcome("offload:gemini:3") is None
    feedback.record_outcome("keepalive:stranske/Workflows#11:codex", durability="durable")
    assert ro.run()["label"]["graded"] == 1
    assert outcome("offload:gemini:3")[:2] == ("PASS", "durable")


def test_an_unjudgeable_merge_is_excluded_from_learning(brain):
    judge_run("offload:gemini:4")
    ledger(brain, "offload:gemini:4", "close")
    merge("unjudgeable")
    assert ro.run()["label"]["excluded"] == 1
    verdict, durability, fclass, _ = outcome("offload:gemini:4")
    assert (verdict, durability, fclass) == (None, "unjudgeable", feedback.UNJUDGEABLE_MERGE)
    assert fclass in feedback.LEARNING_EXCLUDED_FAILURE_CLASSES
    assert not feedback._has_outcome_evidence(durability, verdict, None, failure_class=fclass)


def test_a_rejudged_merge_replaces_the_grade(brain):
    judge_run("offload:gemini:5")
    ledger(brain, "offload:gemini:5", "close")
    merge("durable")
    ro.run()
    feedback.record_outcome("keepalive:stranske/Workflows#11:codex", durability="broke_later")
    out = ro.run()["label"]
    assert out["written"] == 1
    assert outcome("offload:gemini:5")[:2] == ("FAIL", "broke_later")
    assert ro.run()["label"].get("written", 0) == 0  # idempotent once it matches


@pytest.mark.parametrize("decision", ["repair", "evidence"])
def test_a_claim_the_lane_never_closed_on_has_no_rule(brain, decision):
    judge_run("offload:codex:6", agent="codex")
    ledger(brain, "offload:codex:6", decision)
    merge("durable")  # the PR it judged merged and held: still not a grade of this claim
    label = ro.run()["label"]
    assert label[f"awaiting_rule:{decision}"] == 1 and label["no_outcome_rule"] == 1
    # Never graded: an excluded NO_OUTCOME_RULE row says so, instead of no row reading as waiting.
    assert no_rule("offload:codex:6") == f"not_closed_on:{decision}"


def test_ingest_takes_only_runs_that_are_this_subjects_review(brain):
    judge_run("offload:gemini:7", subject="stranske/Workflows#99")  # another issue
    ledger(brain, "offload:gemini:7", "close", name="a")
    judge_run("offload:gemini:8", task_type="offload")  # not a review run
    ledger(brain, "offload:gemini:8", "close", name="b")
    ledger(brain, "offload:gemini:missing", "close", name="c")  # no Brain run
    ledger(brain, None, "close", name="d")  # the closer's CLI fallback: no run id
    ledger(brain, "offload:gemini:9", "close", key="not-a-key", name="e")
    (brain / "targets" / "f.json").write_text("{broken")
    counts = ro.ingest()
    assert counts == {
        "subject_mismatch": 2,
        "unknown_run": 1,
        "no_run_id": 1,
        "malformed": 1,
        "unreadable": 1,
    }
    with feedback._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM review_decisions").fetchone()[0] == 0


def test_the_first_record_of_a_run_is_kept(brain):
    judge_run("offload:gemini:10")
    ledger(brain, "offload:gemini:10", "close")
    assert ro.ingest()["recorded"] == 1
    ledger(brain, "offload:gemini:10", "repair")
    assert ro.ingest()["known"] == 1
    with feedback._conn() as c:
        assert c.execute("SELECT decision, review_of FROM review_decisions").fetchall() == [
            ("close", "stranske/Workflows#11")
        ]


def test_an_orphan_verdict_in_its_own_slot_is_recorded_beside_the_final_call(brain):
    """closer-core 2026-12-05: an orphan's verdict lives in orphan_judgement, apart from the stalled-PR final call."""
    judge_run("offload:gemini:30")
    judge_run("offload:codex:31", agent="codex")
    ledger(brain, "offload:codex:31", "followup")
    path = brain / "targets" / "t.json"
    row = json.loads(path.read_text())
    row["orphan_judgement"] = {
        "at": 1795000000.0,
        "key": "x",
        "strong": False,
        "orphan": True,
        "result": {"decision": "close", "run_id": "offload:gemini:30", "orphan_verdict": "merge"},
    }
    path.write_text(json.dumps(row))
    assert ro.ingest()["recorded"] == 2
    with feedback._conn() as c:
        assert sorted(c.execute("SELECT run_id, decision FROM review_decisions").fetchall()) == [
            ("offload:codex:31", "followup"),
            ("offload:gemini:30", "close"),
        ]


def test_another_writers_outcome_is_never_touched(brain):
    judge_run("offload:gemini:11")
    feedback.record_outcome(
        "offload:gemini:11", adjudicated_verdict="FAIL", notes="research-program"
    )
    ledger(brain, "offload:gemini:11", "close")
    merge("durable")
    assert ro.run()["label"]["foreign_outcome"] == 1
    assert outcome("offload:gemini:11")[0] == "FAIL"


def test_only_the_judged_prs_merge_counts(brain):
    judge_run("offload:gemini:12")
    ledger(brain, "offload:gemini:12", "close")
    merge("broke_later", pr=12)  # a different PR on the same repo
    # Never graded from PR 12. No tracked run made PR 11 or worked issue 10, so (2026-12-16) the
    # sweep can never judge its merge: no outcome rule, rather than a wait that never ends.
    assert ro.run()["label"]["no_tracked_run"] == 1
    assert no_rule("offload:gemini:12") == "no_tracked_run:close"


def test_restore_deletes_only_this_modules_rows(brain):
    judge_run("offload:gemini:13")
    ledger(brain, "offload:gemini:13", "close")
    merge("durable")
    ro.run()
    assert ro.restore() == 1
    assert outcome("offload:gemini:13") is None
    assert outcome("keepalive:stranske/Workflows#11:codex") is not None


def test_probe_counts_the_chain_and_the_post_deploy_pass_number(brain):
    judge_run("offload:gemini:20", ts=100)
    ledger(brain, "offload:gemini:20", "close", name="a")
    judge_run("offload:codex:21", agent="codex", subject="stranske/Workflows#30", ts=300)
    ledger(brain, "offload:codex:21", "close", key="stranske/Workflows#30@31", name="b")
    judge_run("offload:codex:22", agent="codex", ts=300)  # answered unusably: no ledger judgement
    merge("durable")
    merge("broke_later", pr=31)
    ro.run()
    res = ro.probe(since=200)
    assert res["totals"]["judge_runs"] == 3
    assert res["totals"]["decision_recorded"] == 2
    assert res["totals"]["outcome"] == 2
    assert res["families"]["codex"]["fail"] == 1
    assert res["families"]["gemini"]["pass"] == 1
    assert res["pass_number"]["value"] == 1  # only the run made after `since`
    assert res["pass_number"]["passed"] is False
    text = ro.format_probe(res)
    assert "post-deploy outcomes 1 / 100" in text
    assert "decisions 1 of 2 judge runs" in text


def test_a_drained_rail_prints_zeroes_not_silence(brain):
    out = ro.run()
    # no round record at all is reported, never read as "nothing judged"
    assert out == {
        "ingest": {},
        "rounds": {"rounds_missing": 1},
        "opener_rounds": {"rounds_missing": 1},
        "label": {},
    }
    text = ro.format_probe(ro.probe())
    assert "graded 0 (PASS 0, FAIL 0)" in text
    assert "post-deploy outcomes 0 / 100" in text


# --- round records (second unit): both lanes' rounds.jsonl, history included -----------------


def rounds(state, *entries):
    """Append rounds: each entry is (iso ts, [items])."""
    with (state / "rounds.jsonl").open("a") as fh:
        for ts, items in entries:
            fh.write(json.dumps({"ts": ts, "items": items}) + "\n")


def closer_item(decision, *, run_id=None, provider="gemini", target=SUBJECT, pr=PR):
    judge = {"decision": decision, "provider": provider, "strong": False}
    if run_id:
        judge["run_id"] = run_id
    return {"target": target, "pr": pr, "action": "judge", "judge": judge}


REPAIR_PR = 12


def repaired(state, run_id=None, *, provider="gemini", dispatch_judge=True, start="2026-11-27T10"):
    """A `repair` the lane dispatched, its repair PR, and the close on it (`close-met`, commands
    PASS, "repaired by #REPAIR_PR"), as the closer writes those round items."""
    dispatch = dict(
        closer_item("repair", run_id=run_id, provider=provider), action="repair-dispatch"
    )
    if not dispatch_judge:
        del dispatch["judge"]  # a strong judge's retry: the judge ran in an earlier round
    rounds(
        state,
        (f"{start}:00:00Z", [dispatch]),
        (
            f"{start}:15:00Z",
            [{"target": SUBJECT, "pr": PR, "action": "wait-repair", "repair_pr": REPAIR_PR}],
        ),
        (
            f"{start}:30:00Z",
            [
                {
                    "target": SUBJECT,
                    "pr": PR,
                    "action": "close-met",
                    "evidence": "PASS",
                    "repair_pr": REPAIR_PR,
                    "reason": f"repaired by #{REPAIR_PR}; named acceptance commands pass",
                }
            ],
        ),
    )


def ts_of(iso):
    import calendar
    import time

    return calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ"))


def test_a_round_judgement_with_its_run_id_is_recorded_and_graded(brain):
    judge_run("offload:gemini:30")
    rounds(brain, ("2026-11-27T10:00:00Z", [closer_item("close", run_id="offload:gemini:30")]))
    merge("durable")
    out = ro.run()
    assert out["rounds"] == {"recorded": 1}
    assert outcome("offload:gemini:30")[:2] == ("PASS", "durable")
    assert ro.run()["rounds"] == {"known": 1}  # every tick re-reads the file; first record kept


def test_an_old_round_without_a_run_id_joins_the_one_run_inside_it(brain):
    t0, t1 = ts_of("2026-11-20T10:00:00Z"), ts_of("2026-11-20T10:15:00Z")
    judge_run("offload:gemini:31", ts=t0 - 60)  # before the previous round ended: not this one
    judge_run("offload:gemini:32", ts=t0 + 300)
    judge_run("offload:codex:33", agent="codex", ts=t0 + 400)  # another agent
    rounds(
        brain,
        ("2026-11-20T10:00:00Z", []),
        ("2026-11-20T10:15:00Z", [closer_item("close")]),
    )
    merge("durable")
    assert ro.run()["rounds"] == {"recorded": 1}
    assert outcome("offload:gemini:32")[:2] == ("PASS", "durable")
    # Not this round's run, and no other round names it: a day on, it has no recorded decision.
    assert no_rule("offload:gemini:31") == "no_decision_recorded"
    assert t1 > t0


def test_two_same_agent_runs_in_one_round_are_ambiguous_not_guessed(brain):
    t0 = ts_of("2026-11-20T10:00:00Z")
    judge_run("offload:gemini:34", ts=t0 + 100)
    judge_run("offload:gemini:35", ts=t0 + 200)
    rounds(
        brain,
        ("2026-11-20T10:00:00Z", []),
        ("2026-11-20T10:15:00Z", [closer_item("close")]),
        ("2026-11-20T11:00:00Z", [closer_item("close", target="stranske/Workflows#77")]),
    )
    assert ro.ingest_rounds(ro.PRODUCER) == {"ambiguous": 1, "no_run": 1}


def test_a_round_run_id_for_another_issue_is_refused(brain):
    judge_run("offload:gemini:36", subject="stranske/Workflows#99")
    rounds(brain, ("2026-11-27T10:00:00Z", [closer_item("close", run_id="offload:gemini:36")]))
    assert ro.ingest_rounds(ro.PRODUCER) == {"subject_mismatch": 1}


def opener_run(run_id, agent="codex", subject=SUBJECT, ts=None):
    feedback.record_run(
        run_id,
        "offload:" + str(ro.opener_state() / "scratch"),
        "review",
        agent,
        mode="offload",
        routing_metadata={"subject_id": subject, "subject_source": "caller"},
    )
    if ts is not None:
        with feedback._conn() as c:
            c.execute("UPDATE runs SET ts=? WHERE run_id=?", (ts, run_id))


def opener_row(target=SUBJECT, **fields):
    import re

    path = ro.opener_state() / "targets" / (re.sub(r"[^a-z0-9]+", "_", target.lower()) + ".json")
    path.write_text(json.dumps({"target": target, "state": "pr_linked", **fields}))


def opener_item(decision, action, run_id, target=SUBJECT):
    return {
        "target": target,
        "action": action,
        "judge": {"decision": decision, "provider": "codex", "run_id": run_id},
    }


def test_an_acted_opener_start_is_graded_by_the_merge_of_the_pr_it_led_to(brain):
    opener_run("offload:codex:40")
    rounds(
        ro.opener_state(),
        ("2026-11-27T10:00:00Z", [opener_item("start", "start", "offload:codex:40")]),
    )
    assert ro.run()["opener_rounds"] == {"no_pr_yet": 1}  # waits for the opener to link a PR
    opener_row(pr=PR)
    merge("broke_later")
    out = ro.run()
    assert out["opener_rounds"] == {"recorded": 1}
    verdict, durability, _, notes = outcome("offload:codex:40")
    assert (verdict, durability) == ("FAIL", "broke_later")
    assert notes.startswith(ro.OPENER_NOTE_PREFIX)
    assert ro.restore() == 1


def test_an_opener_judgement_the_round_did_not_act_on_is_skipped(brain):
    opener_run("offload:codex:41")
    opener_row(pr=PR)
    rounds(
        ro.opener_state(),
        ("2026-11-27T10:00:00Z", [opener_item("start", "format-unfixed", "offload:codex:41")]),
    )
    assert ro.ingest_rounds(ro.OPENER) == {"not_acted": 1}


def test_an_opener_park_is_recorded_but_has_no_rule(brain):
    opener_run("offload:codex:42")
    rounds(
        ro.opener_state(),
        ("2026-11-27T10:00:00Z", [opener_item("park", "park", "offload:codex:42")]),
    )
    merge("durable")
    out = ro.run()
    assert out["opener_rounds"] == {"recorded": 1}
    assert out["label"]["awaiting_rule:park"] == 1
    assert no_rule("offload:codex:42") == "no_rule_for:park"


def test_probe_counts_the_opener_chain_apart_from_the_pass_number(brain):
    opener_run("offload:codex:43", ts=300)
    opener_row(pr=PR)
    rounds(
        ro.opener_state(),
        ("2026-11-27T10:00:00Z", [opener_item("start", "start", "offload:codex:43")]),
    )
    merge("durable")
    ro.run()
    res = ro.probe(since=200)
    assert res["opener"]["totals"]["outcome"] == 1
    assert res["opener"]["families"]["codex"]["pass"] == 1
    assert res["pass_number"]["value"] == 0  # the pass number is the closer judge's
    assert (
        "review outcomes (opener judge): judge runs 1; decision recorded 1; start 1; graded 1"
        in (ro.format_probe(res))
    )


# --- lever 4: closer `followup` by the fate of the issue it filed; opener `done` by a reopen -----

FILED = "stranske/Workflows#50"
NOW = ts_of("2026-11-27T12:00:00Z")


def fate(state="CLOSED", reason="COMPLETED", prs=(), reopened=(), closed=(), more=False):
    def pr(n, m, *timestamps):
        repo, num = n.rsplit("#", 1) if isinstance(n, str) else ("stranske/Workflows", n)
        merged_at = timestamps[0] if timestamps else ("2026-11-20T00:00:00Z" if m else None)
        return {
            "number": int(num),
            "merged": m,
            "mergedAt": merged_at,
            "repository": {"nameWithOwner": repo},
        }

    return {
        "state": state,
        "stateReason": reason if state == "CLOSED" else None,
        "closedAt": "2026-11-20T00:00:00Z" if state == "CLOSED" else None,
        "timelineItems": {
            "nodes": [{"__typename": "ReopenedEvent", "createdAt": r} for r in reopened]
            + [{"__typename": "ClosedEvent", "createdAt": r} for r in closed]
        },
        "closedByPullRequestsReferences": {
            "pageInfo": {"hasNextPage": more},
            "nodes": [pr(*entry) for entry in prs],
        },
    }


def github(fates: dict, calls: list | None = None):
    """A GraphQL stand-in answering `issue_fates`' aliased query from {`repo#n`: record}."""
    import re

    def gh(query):
        if calls is not None:
            calls.append(query)
        out = {}
        for alias, owner, name, number in re.findall(
            r'(i\d+): repository\(owner:"([^"]+)",name:"([^"]+)"\)\{issue\(number:(\d+)\)', query
        ):
            out[alias] = {"issue": fates.get(f"{owner}/{name}#{number}")}
        return out

    return gh


def filed_followup(brain, run_id="offload:gemini:60", *, provider="gemini", route=None, acted=True):
    """A judged `followup` (an old round, no run id) and, a round later, the item that filed it."""
    judge_run(run_id, agent=provider, ts=ts_of("2026-11-10T10:05:00Z"))
    item = closer_item("followup", provider=provider)
    filing = dict(item, action="followup", followup=int(FILED.rsplit("#", 1)[1]))
    if route:
        filing["route"] = route
    rounds(
        brain,
        ("2026-11-10T10:00:00Z", []),
        ("2026-11-10T10:15:00Z", [item]),
        *([("2026-11-10T11:15:00Z", [filing])] if acted else []),
    )
    ro.ingest_rounds(ro.PRODUCER)


def implemented(durability, pr=51, *, repo="stranske/Workflows", ts=None):
    """The filed follow-up's own merge, as the sweep judged it."""
    run_id = f"keepalive:{repo}#{pr}:codex"
    feedback.record_run(
        run_id, f"{repo}#{pr}", "implement", "codex", pr_number=pr, source="keepalive"
    )
    feedback.record_outcome(run_id, adjudicated_verdict="PASS", merged=1, durability=durability)
    if ts is not None:
        stamp = ts_of(ts) if isinstance(ts, str) else int(ts)
        with feedback._conn() as c:
            c.execute("UPDATE runs SET ts=? WHERE run_id=?", (stamp, run_id))


def test_a_followup_whose_filed_issue_merged_durably_is_a_pass(brain):
    filed_followup(brain)
    implemented("durable")
    calls: list = []
    out = ro.label(now=NOW, _gh=github({FILED: fate(prs=[(51, True), (52, False)])}, calls))
    assert out["written"] == 1 and out["graded"] == 1
    verdict, durability, fclass, notes = outcome("offload:gemini:60")
    assert (verdict, durability, fclass) == ("PASS", "durable", None)
    assert notes.startswith(ro.NOTE_PREFIX) and FILED in notes and "#51" in notes
    assert feedback._is_success(durability, verdict, None)
    # final: the issue is not read again
    assert ro.label(now=NOW, _gh=github({}, calls)).get("written", 0) == 0
    assert len(calls) == 1


@pytest.mark.parametrize("reason", ["NOT_PLANNED", "DUPLICATE"])
def test_a_followup_whose_filed_issue_was_closed_not_done_is_a_fail(brain, reason):
    filed_followup(brain)
    ro.label(now=NOW, _gh=github({FILED: fate(reason=reason)}))
    verdict, durability, fclass, notes = outcome("offload:gemini:60")
    assert (verdict, durability, fclass) == ("FAIL", "abandoned", None)
    assert reason.lower() in notes
    assert not feedback._is_success(durability, verdict, None)


@pytest.mark.parametrize(
    "record, waits",
    [
        (fate(state="OPEN"), "followup_open"),
        (fate(), "closed_without_merge"),
        (fate(prs=[(51, True)]), "no_merge_row"),
        (None, "gh_unanswered"),
    ],
)
def test_a_followup_without_a_final_fate_waits_and_writes_nothing(brain, record, waits):
    filed_followup(brain)
    assert ro.label(now=NOW, _gh=github({FILED: record}))[waits] == 1
    assert outcome("offload:gemini:60") is None


def test_a_followup_whose_filed_work_merged_and_failed_is_not_graded(brain):
    # A failed merge grades whoever implemented the follow-up, not the claim that it was real work.
    filed_followup(brain)
    implemented("reverted")
    assert (
        ro.label(now=NOW, _gh=github({FILED: fate(prs=[(51, True)])}))["followup_merge_failed"] == 1
    )
    assert outcome("offload:gemini:60") is None


def test_a_backlog_route_and_an_unfiled_followup_have_no_rule(brain):
    filed_followup(brain, route="backlog")
    judge_run("offload:codex:61", agent="codex")  # judged followup, never filed
    rounds(brain, ("2026-11-27T10:00:00Z", [closer_item("followup", run_id="offload:codex:61")]))
    ro.ingest_rounds(ro.PRODUCER)
    out = ro.label(now=NOW, _gh=github({FILED: fate(reason="NOT_PLANNED")}))
    assert out["followup_backlog_route"] == 1 and out["followup_not_acted"] == 1
    assert no_rule("offload:gemini:60") == "followup_backlog_route"
    assert no_rule("offload:codex:61") == "followup_not_filed"


def test_a_filing_is_never_credited_to_another_agents_judgement(brain):
    # The latest decision on the issue is gemini's; the filing item names codex: unattributed.
    filed_followup(brain)
    rounds(
        brain,
        (
            "2026-11-10T12:15:00Z",
            [dict(closer_item("followup", provider="codex"), action="followup", followup=50)],
        ),
    )
    with feedback._conn() as c:
        filed, counts = ro.acted_followups(c)
    assert set(filed) == {"offload:gemini:60"} and counts["followup_unattributed"] == 1


def test_a_weak_and_a_strong_judge_in_one_round_are_told_apart_by_agent(brain):
    judge_run("offload:gemini:63", ts=ts_of("2026-11-10T10:05:00Z"))
    judge_run("offload:codex:64", agent="codex", ts=ts_of("2026-11-10T10:06:00Z"))
    rounds(
        brain,
        ("2026-11-10T10:00:00Z", []),
        (
            "2026-11-10T10:15:00Z",
            [closer_item("evidence"), closer_item("followup", provider="codex")],
        ),
        (
            "2026-11-10T11:15:00Z",
            [dict(closer_item("followup", provider="codex"), action="followup", followup=50)],
        ),
    )
    ro.ingest_rounds(ro.PRODUCER)
    with feedback._conn() as c:
        assert ro.acted_followups(c)[0] == {"offload:codex:64": (FILED, "followup")}


def test_a_filing_item_with_its_run_id_is_attributed_directly(brain):
    judge_run("offload:claude:62", agent="claude")
    item = closer_item("followup", provider="claude", run_id="offload:claude:62")
    rounds(brain, ("2026-11-27T10:00:00Z", [dict(item, action="followup", followup=50)]))
    ro.ingest_rounds(ro.PRODUCER)
    with feedback._conn() as c:
        assert ro.acted_followups(c)[0] == {"offload:claude:62": (FILED, "followup")}


def opener_done(run_id="offload:codex:70", when="2026-11-10T10:00:00Z"):
    opener_run(run_id)
    rounds(ro.opener_state(), (when, [opener_item("done", "closed-done", run_id)]))
    ro.ingest_rounds(ro.OPENER)


def test_an_opener_done_that_stays_closed_past_the_grace_is_a_pass(brain):
    opener_done()
    ro.label(now=NOW, _gh=github({SUBJECT: fate()}))
    verdict, durability, _f, notes = outcome("offload:codex:70")
    assert (verdict, durability) == ("PASS", "durable")
    assert notes.startswith(ro.OPENER_NOTE_PREFIX) and "7 days" in notes


def test_an_opener_done_that_was_reopened_is_a_fail(brain):
    opener_done()
    ro.label(now=NOW, _gh=github({SUBJECT: fate(reopened=["2026-11-11T09:00:00Z"])}))
    assert outcome("offload:codex:70")[:2] == ("FAIL", "reopened")


def test_an_opener_done_inside_the_grace_waits(brain):
    opener_done(when="2026-11-25T10:00:00Z")
    assert ro.label(now=NOW, _gh=github({SUBJECT: fate()}))["done_in_grace"] == 1
    assert outcome("offload:codex:70") is None
    # an earlier reopen (before the judge closed it) is not this close's reopen
    opener_done("offload:codex:71", when="2026-11-10T10:00:00Z")
    with feedback._conn() as c:
        c.execute("DELETE FROM review_decisions WHERE run_id='offload:codex:70'")
    ro.label(now=NOW, _gh=github({SUBJECT: fate(reopened=["2026-11-01T00:00:00Z"])}))
    assert outcome("offload:codex:71")[:2] == ("PASS", "durable")


def test_the_probe_prints_each_rule_including_a_drained_zero(brain):
    filed_followup(brain)
    implemented("durable")
    ro.label(now=NOW, _gh=github({FILED: fate(prs=[(51, True)])}))
    text = ro.format_probe(ro.probe())
    assert "rule closer followup: decisions 1, graded 1 (PASS 1, FAIL 0)" in text
    assert "rule opener done: decisions 0, graded 0 (PASS 0, FAIL 0)" in text


def test_a_followup_is_not_graded_from_a_truncated_closing_pr_list(brain):
    filed_followup(brain)
    implemented("durable")
    out = ro.label(now=NOW, _gh=github({FILED: fate(prs=[(51, True)], more=True)}))
    assert out["closing_prs_truncated"] == 1 and outcome("offload:gemini:60") is None


def test_a_closing_pr_in_another_repository_is_looked_up_there(brain):
    filed_followup(brain)
    implemented("reverted")  # stranske/Workflows#51: the same number, the wrong repository
    run_id = "keepalive:stranske/Orchestrator#51:codex"
    feedback.record_run(
        run_id, "stranske/Orchestrator#51", "implement", "codex", pr_number=51, source="keepalive"
    )
    feedback.record_outcome(run_id, adjudicated_verdict="PASS", merged=1, durability="durable")
    ro.label(now=NOW, _gh=github({FILED: fate(prs=[("stranske/Orchestrator#51", True)])}))
    assert outcome("offload:gemini:60")[:2] == ("PASS", "durable")


def test_one_unjudgeable_closing_merge_withholds_the_pass(brain):
    filed_followup(brain)
    implemented("durable")
    implemented("unjudgeable", pr=52)
    ro.label(now=NOW, _gh=github({FILED: fate(prs=[(51, True), (52, True)])}))
    verdict, _d, fclass, _n = outcome("offload:gemini:60")
    assert verdict is None and fclass == feedback.UNJUDGEABLE_MERGE


def test_a_reopen_counts_from_the_judges_own_close(brain):
    # the opener closed at 09:58; its round was written at 10:00
    opener_done(when="2026-11-10T10:00:00Z")
    record = fate(closed=["2026-11-10T09:58:00Z"], reopened=["2026-11-10T09:55:00Z"])
    ro.label(now=NOW, _gh=github({SUBJECT: record}))
    assert outcome("offload:codex:70")[:2] == ("PASS", "durable")  # reopened before that close
    ro.restore()
    record = fate(closed=["2026-11-10T09:58:00Z"], reopened=["2026-11-10T09:59:00Z"])
    ro.label(now=NOW, _gh=github({SUBJECT: record}))
    assert outcome("offload:codex:70")[:2] == ("FAIL", "reopened")  # between close and round


# --- finishing the grading (2026-11-27): PR-run rows, ambiguous rounds, starts on unmerged PRs ---


def test_a_run_on_the_pr_itself_without_a_pr_number_is_its_merge(brain):
    """A local delegate's row names the PR in its target and leaves pr_number empty."""
    judge_run("offload:gemini:80")
    rounds(brain, ("2026-11-27T10:00:00Z", [closer_item("close", run_id="offload:gemini:80")]))
    feedback.record_run("stranske__Workflows_10-codex", SUBJECT, "implement", "codex")
    feedback.record_outcome("stranske__Workflows_10-codex", merged=1, durability="broke_later")
    out = ro.run()  # a row on the ISSUE with no pr_number does not say which PR merged
    assert out["label"] == {"no_merge_row": 1}
    feedback.record_run(
        "stranske__Workflows_11-codex", f"stranske/Workflows#{PR}", "implement", "codex"
    )
    feedback.record_outcome("stranske__Workflows_11-codex", merged=1, durability="durable")
    ro.run()
    assert outcome("offload:gemini:80")[:2] == ("PASS", "durable")


def offload_log(brain, run_id, text):
    _o, agent, ns = run_id.split(":")
    (brain.parent / "logs" / f"offload.{agent}.{ns}.log").write_text(text)


SCHEMA_ECHO = '{"decision": "close" | "evidence" | "repair" | "followup",\n'


def answer(decision):
    return json.dumps({"decision": decision, "criteria": [{"status": "met"}]}, indent=2) + "\n"


def test_an_ambiguous_round_is_resolved_by_each_runs_own_answer(brain):
    t0 = ts_of("2026-11-20T10:00:00Z")
    judge_run("offload:gemini:81", ts=t0 + 100)
    judge_run("offload:gemini:82", ts=t0 + 200)
    judge_run("offload:gemini:83", ts=t0 + 300)
    # The first answered close (pretty-printed, after the prompt's schema echo); the second asked
    # for evidence; the third printed nothing usable. The round acted on close.
    offload_log(
        brain, "offload:gemini:81", "=== header\n" + SCHEMA_ECHO + "noise\n" + answer("close")
    )
    offload_log(brain, "offload:gemini:82", answer("evidence"))
    offload_log(brain, "offload:gemini:83", "OFFLOAD_INCOMPLETE: timeout\n")
    rounds(
        brain,
        ("2026-11-20T10:00:00Z", []),
        ("2026-11-20T10:15:00Z", [closer_item("close")]),
    )
    assert ro.ingest_rounds(ro.PRODUCER) == {"resolved_by_log": 1, "recorded": 1}
    with feedback._conn() as c:
        rows = c.execute("SELECT run_id, decision FROM review_decisions").fetchall()
    assert rows == [("offload:gemini:81", "close")]
    assert ro.ingest_rounds(ro.PRODUCER) == {"resolved_by_log": 1, "known": 1}


def test_two_runs_that_gave_the_same_answer_take_the_latest(brain):
    t0 = ts_of("2026-11-20T10:00:00Z")
    judge_run("offload:codex:84", agent="codex", ts=t0 + 200)
    judge_run("offload:codex:85", agent="codex", ts=t0 + 100)
    event = {
        "type": "item.completed",
        "item": {"type": "agent_message", "text": answer("followup")},
    }
    offload_log(brain, "offload:codex:84", json.dumps(event) + "\n")
    offload_log(brain, "offload:codex:85", answer("followup"))
    rounds(
        brain,
        ("2026-11-20T10:00:00Z", []),
        ("2026-11-20T10:15:00Z", [closer_item("followup", provider="codex")]),
    )
    ro.ingest_rounds(ro.PRODUCER)
    with feedback._conn() as c:
        assert c.execute("SELECT run_id FROM review_decisions").fetchall() == [
            ("offload:codex:84",)
        ]


def test_an_ambiguous_round_whose_logs_do_not_answer_stays_ambiguous(brain):
    t0 = ts_of("2026-11-20T10:00:00Z")
    judge_run("offload:gemini:86", ts=t0 + 100)
    judge_run("offload:gemini:87", ts=t0 + 200)
    offload_log(brain, "offload:gemini:86", answer("repair"))  # not the decision the round acted on
    rounds(
        brain,
        ("2026-11-20T10:00:00Z", []),
        ("2026-11-20T10:15:00Z", [closer_item("close")]),
    )
    assert ro.ingest_rounds(ro.PRODUCER) == {"ambiguous": 1}


def abandoned(pr=PR):
    run_id = f"remote:stranske/Workflows#{pr}:codex"
    feedback.record_run(
        run_id, f"stranske/Workflows#{pr}", "implement", "codex", pr_number=pr, source="keepalive"
    )
    feedback.record_outcome(run_id, merged=0, durability="abandoned")


@pytest.mark.parametrize(
    "record, verdict, durability",
    [
        (fate(reason="NOT_PLANNED"), "FAIL", "abandoned"),
        (fate(prs=[(51, True)]), "PASS", "durable"),
    ],
)
def test_an_opener_start_whose_pr_closed_unmerged_is_graded_by_the_issue(
    brain, record, verdict, durability
):
    opener_run("offload:codex:88")
    opener_row(pr=PR)
    rounds(
        ro.opener_state(),
        ("2026-11-27T10:00:00Z", [opener_item("start", "start", "offload:codex:88")]),
    )
    abandoned()
    implemented("durable", pr=51)  # another PR delivered the issue (used by the PASS case)
    ro.ingest_rounds(ro.OPENER)
    ro.label(now=NOW, _gh=github({SUBJECT: record}))
    got = outcome("offload:codex:88")
    assert got[:2] == (verdict, durability)
    assert got[3].startswith(ro.OPENER_NOTE_PREFIX) and "closed unmerged" in got[3]


def test_a_close_on_a_pr_closed_unmerged_is_final_and_has_no_rule(brain):
    judge_run("offload:gemini:89")
    rounds(brain, ("2026-11-27T10:00:00Z", [closer_item("close", run_id="offload:gemini:89")]))
    abandoned()
    out = ro.run()
    assert out["label"]["pr_closed_unmerged"] == 1
    assert no_rule("offload:gemini:89") == "close_on_unmerged_pr"


# NO OUTCOME RULE (2026-12-16). A lane-judge run no rule can grade had no outcome row and read as
# waiting forever: 1,830 of feedback-store's 2,353 `open` runs on the live Brain that day. It now
# carries one excluded row, recomputed every pass, and loses it when a rule or a wait covers it.

OLD = ts_of("2026-11-20T10:00:00Z")


def test_a_never_graded_run_is_excluded_not_open_in_the_shared_classifier(brain):
    import capability_effectiveness as ce

    judge_run("offload:codex:100", agent="codex")
    ledger(brain, "offload:codex:100", "repair")
    ro.run()
    verdict, durability, fclass, _ = outcome("offload:codex:100")
    assert fclass in feedback.LEARNING_EXCLUDED_FAILURE_CLASSES
    assert not feedback._has_outcome_evidence(durability, verdict, None, failure_class=fclass)
    edge = {"verifier_verdict": None, "adjudicated_verdict": verdict, "merged": None}
    assert ce._classify({**edge, "durability": durability, "failure_class": fclass}) == "excluded"
    # Without the row it is the case this fixes: no outcome at all reads as waiting.
    assert ce._classify({**edge, "durability": None, "failure_class": None}) == "open"


def test_a_judge_run_with_no_decision_is_taken_only_after_the_window(brain):
    now = int(__import__("time").time())
    judge_run("offload:gemini:101", ts=now - 600)  # still inside the window: may yet be recorded
    judge_run("offload:gemini:102", ts=OLD)  # failed, unusable or superseded: never recorded
    judge_run("offload:cursor:103", agent="cursor", subject="park-triage:" + SUBJECT, ts=OLD)
    with feedback._conn() as c:  # park triage judges from its own scratch directory
        c.execute(
            "UPDATE runs SET target=? WHERE run_id=?",
            ("offload:" + str(ro.closer_state() / "scratch" / "triage"), "offload:cursor:103"),
        )
    opener_run("offload:codex:104", ts=OLD)  # judged, the round did not act on it
    opener_run("offload:codex:105", ts=OLD)  # an acted start whose PR is not linked yet
    rounds(
        ro.opener_state(),
        (
            "2026-11-20T10:05:00Z",
            [
                opener_item("start", "no-capacity", "offload:codex:104"),
                opener_item("start", "start", "offload:codex:105"),
            ],
        ),
    )
    lab = ro.run()["label"]
    assert outcome("offload:gemini:101") is None and lab["unrecorded_in_window"] == 1
    assert no_rule("offload:gemini:102") == "no_decision_recorded"
    assert no_rule("offload:cursor:103") == "judge_kind:park-triage"
    assert no_rule("offload:codex:104") == "not_acted:no-capacity"
    assert outcome("offload:codex:105") is None and lab["unrecorded_acted"] == 1
    assert lab["no_outcome_rule"] == 3
    # The PR links: the start is recorded and graded, and it never carried a no-rule row.
    opener_row(pr=PR)
    merge("durable")
    ro.run()
    assert outcome("offload:codex:105")[:2] == ("PASS", "durable")


def test_a_rule_or_a_record_that_arrives_later_clears_the_row(brain, monkeypatch):
    judge_run("offload:gemini:106", ts=OLD)
    ro.run()
    assert no_rule("offload:gemini:106") == "no_decision_recorded"
    ledger(brain, "offload:gemini:106", "repair")  # its decision is recorded after all
    ro.run()
    assert no_rule("offload:gemini:106") == "not_closed_on:repair"
    # The lane later closes the issue on that repair: the run is graded, not left excluded.
    repaired(brain, "offload:gemini:106")
    merge("pending", pr=REPAIR_PR)
    lab = ro.run()["label"]
    assert lab["pending"] == 1 and lab["no_rule_cleared"] == 1  # waiting is not "no rule"
    assert outcome("offload:gemini:106") is None
    feedback.record_outcome(f"keepalive:stranske/Workflows#{REPAIR_PR}:codex", durability="durable")
    ro.run()
    assert outcome("offload:gemini:106")[:3] == ("PASS", "durable", None)


def test_an_unfiled_followup_that_is_filed_later_is_graded(brain):
    filed_followup(brain, acted=False)
    ro.label(now=NOW, _gh=github({}))
    assert no_rule("offload:gemini:60") == "followup_not_filed"
    rounds(
        brain,
        (
            "2026-11-10T11:15:00Z",
            [dict(closer_item("followup"), action="followup", followup=50)],
        ),
    )
    lab = ro.label(now=NOW, _gh=github({FILED: fate(reason="NOT_PLANNED")}))
    assert lab["no_rule_cleared"] == 1
    assert outcome("offload:gemini:60")[:3] == ("FAIL", "abandoned", None)


def test_a_grade_and_another_writers_row_are_never_replaced(brain):
    judge_run("offload:gemini:107", ts=OLD)
    judge_run("offload:gemini:108", ts=OLD)
    with feedback._conn() as c:
        ro._write(c, "offload:gemini:107", "PASS", "durable", None, ro.NOTE_PREFIX + "x", Counter())
    feedback.record_outcome("offload:gemini:108", adjudicated_verdict="FAIL", notes="other writer")
    lab = ro.run()["label"]
    assert (lab["no_rule_kept_grade"], lab["foreign_outcome"]) == (1, 1)
    assert outcome("offload:gemini:107")[:2] == ("PASS", "durable")
    assert outcome("offload:gemini:108")[0] == "FAIL"


def test_the_no_rule_line_prints_zero_when_drained_and_restore_takes_only_these_rows(brain):
    judge_run("offload:gemini:109", ts=OLD)
    judge_run("offload:gemini:110")
    ledger(brain, "offload:gemini:110", "close")
    merge("durable")
    lab = ro.run()["label"]
    assert ro.no_rule_line(lab).startswith(
        "review_outcomes: no outcome rule 1 (no_decision_recorded 1); written 1, cleared 0"
    )
    assert ro.restore(no_rule_only=True) == 1
    assert outcome("offload:gemini:110")[:2] == ("PASS", "durable")
    ledger(brain, "offload:gemini:109", "close", name="later")
    lab = ro.run()["label"]
    # Drained: the line says zero, it does not fall silent.
    assert ro.no_rule_line(lab).startswith("review_outcomes: no outcome rule 0; written 0")


def test_the_value_chain_counts_a_no_rule_row_as_ungraded_not_excluded(brain):
    judge_run("offload:codex:111", agent="codex")
    ledger(brain, "offload:codex:111", "evidence")
    ro.run()
    with feedback._conn() as c:
        chain, totals = ro._chain(c, ro.PRODUCER, ro.closer_state(), 0)
    assert (totals["no_rule"], totals.get("excluded", 0), totals.get("outcome", 0)) == (1, 0, 0)


# EVERY SEAT, AND NO TEST (2026-12-16, follow-ups of #1879). Measured on a copy of the live Brain:
# 226 hosted-seat judge runs with no recorded decision waited as open forever (their target is the
# lane path under the runner's home, which the rule did not read); 25 judge runs from dry-run and test
# lane states sat in the live Brain with nothing to grade them (13 in feedback-store's `open`); and 12
# `close` decisions on Deliverable-Render#195, a Renovate PR no tracked run made, waited forever.


def _hosted(state, *parts):
    """The hosted seat's path for this machine's lane state `state` (HOME is the test's tmp_path)."""
    return "offload:" + str(
        ro.HOSTED_SEAT_HOME / state.relative_to(state.parent) / "scratch" / "/".join(parts)
    ).rstrip("/")


def test_a_hosted_seat_judge_run_with_no_decision_is_no_rule_like_a_local_one(brain, monkeypatch):
    monkeypatch.setenv("HOME", str(brain.parent))  # the lane states sit under this machine's home
    judge_run("offload:gemini:120", ts=OLD)
    judge_run("offload:cursor:121", agent="cursor", subject="park-triage:" + SUBJECT, ts=OLD)
    opener_run("offload:claude:122", agent="claude", ts=OLD)
    judge_run("offload:gemini:123")  # hosted, but still inside the window: may yet be recorded
    targets = {
        "offload:gemini:120": _hosted(brain),
        "offload:cursor:121": _hosted(brain, "triage"),
        "offload:claude:122": _hosted(ro.opener_state()),
        "offload:gemini:123": _hosted(brain),
    }
    assert targets["offload:gemini:120"] == "offload:/home/runner/closer-core/scratch"
    with feedback._conn() as c:
        for run_id, target in targets.items():
            c.execute("UPDATE runs SET target=? WHERE run_id=?", (target, run_id))
    lab = ro.run()["label"]
    assert no_rule("offload:gemini:120") == "no_decision_recorded"
    assert no_rule("offload:cursor:121") == "judge_kind:park-triage"
    assert no_rule("offload:claude:122") == "no_decision_recorded"
    assert outcome("offload:gemini:123") is None and lab["unrecorded_in_window"] == 1
    assert lab["no_outcome_rule"] == 3 and lab.get("non_production_run", 0) == 0
    # Its closer ledger row travels to this machine: the decision is recorded and graded.
    ledger(brain, "offload:gemini:120", "close")
    merge("durable")
    ro.run()
    assert outcome("offload:gemini:120")[:3] == ("PASS", "durable", None)


def test_a_state_outside_home_has_no_hosted_twin(monkeypatch):
    # A fixed home: on a GitHub runner Path.home() IS /home/runner, where a state is its own twin.
    monkeypatch.setenv("HOME", "/Users/owner")
    assert ro.seat_states(Path("/elsewhere/closer-core")) == (Path("/elsewhere/closer-core"),)
    home = Path("/Users/owner/.codex/orchestrator/closer-core")
    assert ro.seat_states(home) == (home, Path("/home/runner/.codex/orchestrator/closer-core"))
    # On the hosted seat itself the two coincide, and the seat is listed once.
    monkeypatch.setenv("HOME", "/home/runner")
    runner = Path("/home/runner/.codex/orchestrator/closer-core")
    assert ro.seat_states(runner) == (runner,)


def test_park_triage_run_by_hand_beside_the_seat_is_non_production(brain):
    # 2026-11-11: dry and manual park triage ran in the production state, from scratch/triage-dry and
    # scratch/triage-manual-<n>. No lane writes those directories, so the runs are no production judgement.
    seat = ro.closer_state() / "scratch"
    rows = {
        "offload:codex:140": (seat / "triage-dry", "park-triage-dry:" + SUBJECT),
        "offload:gemini:141": (seat / "triage-manual-0", "park-triage:" + SUBJECT),
        "offload:gemini:142": (seat / "triage", "park-triage:" + SUBJECT),  # the seat's own: waits
    }
    for run_id, (cwd, subject) in rows.items():
        feedback.record_run(
            run_id,
            "offload:" + str(cwd),
            "review",
            run_id.split(":")[1],
            mode="offload",
            routing_metadata={"subject_id": subject},
        )
    lab = ro.run()["label"]
    assert lab["non_production_run"] == 2 and lab["non_prod_written"] == 2
    for run_id in ("offload:codex:140", "offload:gemini:141"):
        verdict, durability, fclass, notes = outcome(run_id)
        assert (verdict, fclass) == (None, feedback.NON_PRODUCTION_RUN)
        assert "beside the seat's judge directory" in notes and "a manual or dry run" in notes
        assert str(rows[run_id][0]) in notes  # the note names the directory the run came from
    assert outcome("offload:gemini:142") is None


def test_a_judge_run_from_a_dry_run_or_test_state_is_non_production_at_once(brain, tmp_path):
    import capability_effectiveness as ce

    dry = tmp_path / "scratchpad" / "dryrun-state"
    rows = {
        "offload:cursor:130": ("offload:" + str(dry / "scratch"), SUBJECT, "review"),
        "offload:gemini:131": (
            "offload:" + str(dry / "scratch" / "triage"),
            "park-triage:" + SUBJECT,
            "review",
        ),
        "offload:codex:132": (
            "offload:" + str(tmp_path / "opener-dry" / "scratch"),
            SUBJECT,
            "review",
        ),
        # Not a lane judge's: no lane subject, another task type, another directory.
        "offload:codex:133": ("offload:" + str(dry / "scratch"), None, "review"),
        "offload:codex:134": ("offload:" + str(dry / "scratch"), SUBJECT, "implement"),
        "offload:codex:135": ("offload:" + str(tmp_path / "scratchpad"), SUBJECT, "review"),
    }
    for run_id, (target, subject, task_type) in rows.items():
        meta = {"subject_id": subject} if subject else {}
        feedback.record_run(
            run_id, target, task_type, run_id.split(":")[1], mode="offload", routing_metadata=meta
        )
    judge_run("offload:gemini:136")  # this machine's seat, inside the window: untouched
    lab = ro.run()["label"]
    assert lab["non_production_run"] == 3 and lab["non_prod_written"] == 3
    for run_id in ("offload:cursor:130", "offload:gemini:131", "offload:codex:132"):
        verdict, durability, fclass, notes = outcome(run_id)
        assert (verdict, durability, fclass) == (
            None,
            feedback.DURABILITY_UNJUDGEABLE,
            feedback.NON_PRODUCTION_RUN,
        )
        assert "non_production_caller" in notes and "no production seat" in notes
        edge = {"verifier_verdict": None, "adjudicated_verdict": None, "merged": None}
        assert (
            ce._classify({**edge, "durability": durability, "failure_class": fclass}) == "excluded"
        )
    assert outcome("offload:codex:132")[3].startswith(ro.OPENER_NOTE_PREFIX)
    assert feedback.NON_PRODUCTION_RUN in feedback.LEARNING_EXCLUDED_FAILURE_CLASSES
    for run_id in (
        "offload:codex:133",
        "offload:codex:134",
        "offload:codex:135",
        "offload:gemini:136",
    ):
        assert outcome(run_id) is None, run_id
    assert "from no production seat (a dry run or a test) 3, written 3" in ro.no_rule_line(lab)
    # Idempotent, and the line still prints when nothing is left (it never falls silent).
    again = ro.run()["label"]
    assert again["non_production_run"] == 3 and again.get("non_prod_written", 0) == 0
    assert ro.restore(no_rule_only=True) == 3
    assert "from no production seat (a dry run or a test) 0" in ro.no_rule_line(Counter())


def test_a_non_production_row_is_cleared_when_its_state_becomes_a_seat(
    brain, monkeypatch, tmp_path
):
    dry = tmp_path / "dryrun-state"
    feedback.record_run(
        "offload:codex:140",
        "offload:" + str(dry / "scratch"),
        "review",
        "codex",
        mode="offload",
        routing_metadata={"subject_id": SUBJECT},
    )
    ro.run()
    assert outcome("offload:codex:140")[2] == feedback.NON_PRODUCTION_RUN
    monkeypatch.setenv("CLOSER_CORE_STATE", str(dry))  # the same state is a seat's after all
    with feedback._conn() as c:
        c.execute("UPDATE runs SET ts=? WHERE run_id=?", (OLD, "offload:codex:140"))
    lab = ro.run()["label"]
    assert lab.get("non_prod_cleared", 0) == 0  # replaced in one write, by the seat's own rule
    assert no_rule("offload:codex:140") == "no_decision_recorded"


def test_a_close_on_a_pr_no_tracked_run_made_has_no_rule_and_grades_once_a_run_appears(brain):
    judge_run("offload:gemini:150")
    ledger(brain, "offload:gemini:150", "close")  # judged at 1795000000 (the ledger's `at`)
    ro.ingest()
    lab = ro.label(now=1795000000 + 600)  # inside the window: its run may yet be recorded
    assert lab["no_merge_row"] == 1 and outcome("offload:gemini:150") is None
    lab = ro.label(now=1795000000 + ro.DECISION_RECORD_WINDOW_SECONDS + 1)
    assert lab["no_tracked_run"] == 1
    assert no_rule("offload:gemini:150") == "no_tracked_run:close"
    # A run on the issue may still carry the PR: it waits, as before.
    feedback.record_run("stranske__Workflows_10-codex", SUBJECT, "implement", "codex")
    assert ro.run()["label"]["no_merge_row"] == 1 and outcome("offload:gemini:150") is None
    # The PR's own run is recorded and its merge judged: graded, the no-rule row gone.
    merge("durable")
    ro.run()
    assert outcome("offload:gemini:150")[:3] == ("PASS", "durable", None)


# CLOSED ON THE CLAIM (2026-12-17): an `evidence` or `repair` decision the lane closed the issue on is
# graded by the merge that close relied on, with the `close` rule; any other one has no rule.


def evidence_closed(state, run_id, *, provider="gemini", with_run_id=True):
    judge_run(run_id, agent=provider, ts=ts_of("2026-11-27T09:55:00Z"))
    item = closer_item("evidence", run_id=run_id if with_run_id else None, provider=provider)
    rounds(
        state,
        ("2026-11-27T09:50:00Z", []),
        ("2026-11-27T10:00:00Z", [dict(item, action="close-met", evidence="PASS")]),
    )


@pytest.mark.parametrize("durability", ["durable", "broke_later"])
@pytest.mark.parametrize("with_run_id", [True, False])
def test_an_evidence_the_lane_closed_on_is_graded_by_the_merge_it_judged(
    brain, durability, with_run_id
):
    evidence_closed(brain, "offload:gemini:120", with_run_id=with_run_id)
    merge(durability)
    lab = ro.run()["label"]
    verdict, stored, fclass, notes = outcome("offload:gemini:120")
    assert (verdict, stored, fclass) == (
        "PASS" if durability == "durable" else "FAIL",
        durability,
        None,
    )
    assert "the lane closed the issue on it" in notes and "stranske/Workflows#11" in notes
    assert lab.get("awaiting_rule:evidence", 0) == 0


def test_an_evidence_whose_commands_never_passed_is_not_closed_on(brain):
    judge_run("offload:gemini:121", ts=ts_of("2026-11-27T09:55:00Z"))
    item = closer_item("evidence", run_id="offload:gemini:121")
    # Out of the lane's scope: the commands never ran ("would"), so nothing was closed on it.
    rounds(brain, ("2026-11-27T10:00:00Z", [dict(item, would=True)]))
    merge("durable")  # the PR merged and held: that is not this claim's fact
    ro.run()
    assert no_rule("offload:gemini:121") == "not_closed_on:evidence"


@pytest.mark.parametrize("with_run_id", [True, False])
def test_a_repair_the_lane_closed_on_is_graded_by_its_repair_prs_merge(brain, with_run_id):
    judge_run("offload:gemini:122", ts=ts_of("2026-11-27T09:55:00Z"))
    repaired(brain, "offload:gemini:122" if with_run_id else None)
    merge("durable")  # the ORIGINAL PR held ...
    merge("broke_later", pr=REPAIR_PR)  # ... the repair the close relied on did not
    ro.run()
    verdict, stored, _fclass, notes = outcome("offload:gemini:122")
    assert (verdict, stored) == ("FAIL", "broke_later")
    assert f"stranske/Workflows#{REPAIR_PR}" in notes


def test_a_repair_close_whose_dispatch_names_no_judge_is_unattributed(brain):
    judge_run("offload:gemini:123", ts=ts_of("2026-11-27T09:55:00Z"))
    ledger(brain, "offload:gemini:123", "repair")
    repaired(brain, dispatch_judge=False)
    merge("durable", pr=REPAIR_PR)
    lab = ro.run()["label"]
    assert lab["claim_unattributed:repair"] == 1  # never guessed
    assert no_rule("offload:gemini:123") == "not_closed_on:repair"


def test_the_probe_lists_a_rule_line_for_each_claim_decision(brain):
    text = ro.format_probe(ro.probe())
    assert "rule closer evidence: decisions 0, graded 0" in text
    assert "rule closer repair: decisions 0, graded 0" in text


def test_a_close_naming_another_issues_judge_run_does_not_grade_it(brain):
    """A `judge.run_id` must be a decision on the SAME issue and PR as the close that names it;
    a run recorded on another issue is never graded by this close's merge."""
    judge_run(
        "offload:gemini:124", subject="stranske/Workflows#20", ts=ts_of("2026-11-27T09:55:00Z")
    )
    ledger(brain, "offload:gemini:124", "evidence", key="stranske/Workflows#20@21")
    item = closer_item("evidence", run_id="offload:gemini:124")  # names #20's run on #10's close
    rounds(brain, ("2026-11-27T10:00:00Z", [dict(item, action="close-met", evidence="PASS")]))
    merge("durable")
    lab = ro.run()["label"]
    assert lab["claim_unattributed:evidence"] == 1
    assert no_rule("offload:gemini:124") == "not_closed_on:evidence"  # not graded


def test_a_repair_pr_named_before_any_dispatch_is_never_claimed_by_a_later_one(brain):
    """The repair decision is the dispatch current when its PR was FIRST named. A PR first named
    with no dispatch before it (an unreadable line, say) stays unattributed: a later dispatch on
    the same PR did not start it."""
    judge_run("offload:gemini:125", ts=ts_of("2026-11-27T10:10:00Z"))
    dispatch = dict(closer_item("repair", run_id="offload:gemini:125"), action="repair-dispatch")
    wait = {"target": SUBJECT, "pr": PR, "action": "wait-repair", "repair_pr": REPAIR_PR}
    close = {
        "target": SUBJECT,
        "pr": PR,
        "action": "close-met",
        "evidence": "PASS",
        "repair_pr": REPAIR_PR,
        "reason": f"repaired by #{REPAIR_PR}; named acceptance commands pass",
    }
    rounds(
        brain,
        ("2026-11-27T10:00:00Z", [wait]),
        ("2026-11-27T10:15:00Z", [dispatch]),
        ("2026-11-27T10:30:00Z", [close]),
    )
    merge("durable", pr=REPAIR_PR)
    lab = ro.run()["label"]
    assert lab["claim_unattributed:repair"] == 1
    assert no_rule("offload:gemini:125") == "not_closed_on:repair"  # not graded


def test_a_hosted_opener_start_is_recorded_from_the_hosted_round_records(brain):
    """2026-12-17: the hosted seat's rounds reach this machine as `rounds-hosted.jsonl` beside the
    lane's own file (lane_state.py replay_hosted_rounds); before that a hosted opener's decision
    could never be recorded."""
    feedback.record_run(
        "offload:codex:140",
        "offload:/home/runner/.codex/orchestrator/opener-core/scratch",
        "review",
        "codex",
        mode="offload",
        routing_metadata={"subject_id": SUBJECT, "subject_source": "caller"},
    )
    rounds(ro.opener_state(), ("2026-11-27T09:00:00Z", []))  # the lane's own file: a local round
    with (ro.opener_state() / ro.HOSTED_ROUNDS).open("a") as fh:
        item = opener_item("start", "start", "offload:codex:140")
        fh.write(json.dumps({"ts": "2026-11-27T10:00:00Z", "items": [item]}) + "\n")
    opener_row(pr=PR)
    merge("durable")
    out = ro.run()
    assert out["opener_rounds"]["recorded"] == 1
    assert outcome("offload:codex:140")[:2] == ("PASS", "durable")


# --- park triage and its evidence judges (owner decision 2026-12-17) ---------------------------

PARKED = "stranske/Workflows#70"
PARK_ROUND = "2026-11-15T10:00:00Z"


def park_run(run_id, kind="triage", *, agent="gemini", ts="2026-11-15T09:30:00Z", target=PARKED):
    prefix, sub = ro.PARK_KINDS[kind]
    cwd = ro.closer_state() / "scratch" / sub.rstrip("/")
    if kind == "host":
        cwd = cwd / "host-x1" / "repo"  # the host runner's fresh clone
    feedback.record_run(
        run_id,
        "offload:" + str(cwd),
        "review",
        agent,
        mode="offload",
        routing_metadata={"subject_id": prefix + target},
    )
    with feedback._conn() as c:
        c.execute("UPDATE runs SET ts=? WHERE run_id=?", (ts_of(ts), run_id))


def park_item(action, *, target=PARKED, run_id=None):
    item = {"phase": "park-triage", "action": action, "target": target}
    if run_id:
        item["run_id"] = run_id
    return item


def park_round(state, *items, at=PARK_ROUND, before="2026-11-15T09:00:00Z"):
    rounds(state, (before, []), (at, list(items)))


def test_an_obsolete_close_that_held_seven_days_is_a_pass_and_a_reopened_one_a_fail(brain):
    park_run("offload:gemini:300")
    park_round(brain, park_item("triage:obsolete"))
    closed = ["2026-11-15T09:59:50Z"]  # the round's timestamp is written after its close
    out = ro.label(now=NOW, _gh=github({PARKED: fate(reason="NOT_PLANNED", closed=closed)}))
    assert out["park_pass:triage:obsolete"] == 1
    verdict, durability, fclass, notes = outcome("offload:gemini:300")
    assert (verdict, durability, fclass) == ("PASS", "durable", None)
    assert "park triage triage:obsolete on stranske/Workflows#70" in notes
    assert "stayed closed 7 days" in notes
    assert ro.label(now=NOW, _gh=github({}))["park_final"] == 1  # final: not re-read
    reopened = fate(reason="NOT_PLANNED", closed=closed, reopened=["2026-11-16T00:00:00Z"])
    with feedback._conn() as c:
        c.execute("DELETE FROM outcomes WHERE run_id='offload:gemini:300'")
    ro.label(now=NOW, _gh=github({PARKED: reopened}))
    assert outcome("offload:gemini:300")[:2] == ("FAIL", "reopened")


def test_a_close_inside_the_grace_waits_with_no_row(brain):
    park_run("offload:codex:301", "collect", agent="codex", ts="2026-11-25T09:30:00Z")
    park_round(
        brain,
        park_item("collect:all_met"),
        at="2026-11-25T10:00:00Z",
        before="2026-11-25T09:00:00Z",
    )
    out = ro.label(now=NOW, _gh=github({PARKED: fate(closed=["2026-11-25T09:59:00Z"])}))
    assert out["park_wait:done_in_grace"] == 1
    assert outcome("offload:codex:301") is None


def test_a_converge_is_graded_by_the_delivery_that_followed_the_revive(brain):
    park_run("offload:gemini:310")
    park_round(brain, park_item("triage:converge"))
    implemented("broke_later", pr=50, ts="2026-11-14T00:00:00Z")
    implemented("durable", pr=51, ts="2026-11-15T09:30:00Z")
    issue = fate(prs=[(50, True, "2026-11-14T00:00:00Z"), (51, True, PARK_ROUND)])
    calls: list = []
    ro.label(now=NOW, _gh=github({PARKED: issue}, calls))
    verdict, durability, _fclass, notes = outcome("offload:gemini:310")
    assert (verdict, durability) == ("PASS", "durable")
    assert "revived the issue with a changed input" in notes
    assert "mergedAt" in calls[0]


@pytest.mark.parametrize("tracked", [True, False], ids=["tracked", "untracked"])
def test_a_converge_preserves_a_post_revive_merge_without_a_sweep_outcome(brain, tracked):
    run_id = "offload:gemini:317"
    park_run(run_id)
    park_round(brain, park_item("triage:converge"))
    if tracked:
        feedback.record_run(
            "keepalive:stranske/Workflows#51:codex",
            "stranske/Workflows#51",
            "implement",
            "codex",
            pr_number=51,
            source="keepalive",
        )
    out = ro.label(now=NOW, _gh=github({PARKED: fate(prs=[(51, True)])}))
    if tracked:
        assert out["park_wait:no_merge_row"] == 1
        assert outcome(run_id) is None
    else:
        assert no_rule(run_id) == "converge_no_tracked_run"


def test_a_converge_waits_when_a_merged_pr_has_no_merge_timestamp(brain):
    run_id = "offload:gemini:318"
    park_run(run_id)
    park_round(brain, park_item("triage:converge"))
    implemented("durable", pr=51, ts=PARK_ROUND)
    out = ro.label(now=NOW, _gh=github({PARKED: fate(prs=[(51, True, None)])}))
    assert out["park_wait:closing_prs_truncated"] == 1
    assert outcome(run_id) is None


def test_pre_revive_merge_poison_converge_when_delivery_is_not_anchored(brain):
    """A historical closing PR is eligible for ordinary follow-ups but predates a revive."""
    pre = 633
    target = "stranske/Orchestrator#599"
    implemented("durable", pr=pre, repo="stranske/Orchestrator", ts="2026-10-17T00:00:00Z")
    issue = fate(
        prs=[(f"stranske/Orchestrator#{pre}", True, "2026-10-17T01:19:52Z")],
        closed=["2026-10-17T00:00:00Z", "2026-11-15T00:00:00Z"],
        reopened=["2026-10-17T03:00:00Z"],
    )
    issue["closedAt"] = "2026-11-15T00:00:00Z"
    round_ts = ts_of("2026-11-12T10:00:00Z")
    with feedback._conn() as c:
        unanchored = ro.grade_followup(c, target, issue, delivery_since=None)
        anchored = ro.grade_followup(c, target, issue, delivery_since=round_ts)
    assert unanchored[:2] == ("PASS", "durable")
    assert anchored[:2] == (None, "closed_without_merge")


def test_grade_park_converge_passes_round_ts_as_delivery_since(monkeypatch, brain):
    target = "stranske/Orchestrator#599"
    round_ts = ts_of("2026-11-12T10:00:00Z")
    issue = fate(
        reopened=["2026-10-17T03:00:00Z"],
        closed=["2026-11-15T00:00:00Z"],
    )
    seen: list[int | None] = []

    def stub_followup(c, filed, iss, *, delivery_since=None):
        seen.append(delivery_since)
        return None, "followup_open", None, ""

    monkeypatch.setattr(ro, "grade_followup", stub_followup)
    with feedback._conn() as c:
        ro._grade_park(
            c,
            [("offload:gemini:1", "triage:converge", target, round_ts)],
            {target: issue},
            ts_of("2026-12-01T00:00:00Z"),
            3600,
            Counter(),
        )
    assert seen == [round_ts]


def test_grade_park_converge_ignores_a_merge_after_an_earlier_reopen(brain):
    """An earlier reopen and merge both predate the revive round being graded."""
    run_id = "offload:gemini:315"
    pre = 633
    target = "stranske/Orchestrator#599"
    park_run(run_id, target=target, ts="2026-11-12T09:30:00Z")
    implemented("durable", pr=pre, repo="stranske/Orchestrator", ts="2026-10-17T04:00:00Z")
    issue = fate(
        prs=[(f"stranske/Orchestrator#{pre}", True, "2026-10-17T05:00:00Z")],
        closed=["2026-10-17T05:00:00Z", "2026-11-15T00:00:00Z"],
        reopened=["2026-10-17T03:00:00Z"],
    )
    issue["closedAt"] = "2026-11-15T00:00:00Z"
    round_ts = ts_of("2026-11-12T10:00:00Z")
    counts: Counter = Counter()
    with feedback._conn() as c:
        ro._grade_park(
            c,
            [(run_id, "triage:converge", target, round_ts)],
            {target: issue},
            ts_of("2026-12-01T00:00:00Z"),
            3600,
            counts,
        )
    assert counts.get("park_pass:triage:converge", 0) == 0
    assert counts["no_outcome_rule"] == 1
    assert no_rule(run_id) == "converge_closed_without_merge"


def test_a_converge_ignores_a_pre_revive_durable_close(brain):
    # stranske/Orchestrator#599: closed by #633, reopened, converged, closed with no post-revive merge.
    pre = 633
    implemented("durable", pr=pre, repo="stranske/Orchestrator", ts="2026-10-17T00:00:00Z")
    park_run(
        "offload:gemini:315",
        target="stranske/Orchestrator#599",
        ts="2026-11-12T09:30:00Z",
    )
    park_round(
        brain,
        park_item("triage:converge", target="stranske/Orchestrator#599"),
        at="2026-11-12T10:00:00Z",
        before="2026-11-12T09:00:00Z",
    )
    issue = fate(
        prs=[(f"stranske/Orchestrator#{pre}", True, "2026-10-17T01:19:52Z")],
        closed=["2026-10-17T00:00:00Z", "2026-11-15T00:00:00Z"],
        reopened=["2026-10-17T03:00:00Z"],
    )
    issue["closedAt"] = "2026-11-15T00:00:00Z"
    out = ro.label(now=NOW, _gh=github({"stranske/Orchestrator#599": issue}))
    assert out.get("park_pass:triage:converge", 0) == 0
    verdict, _dur, fclass, notes = outcome("offload:gemini:315")
    assert (verdict, fclass) == (None, feedback.NO_OUTCOME_RULE)
    assert "converge_closed_without_merge" in notes


def test_a_converge_grades_the_post_revive_merge_not_an_earlier_failed_one(brain):
    target = "stranske/Orchestrator#600"
    implemented("broke_later", pr=100, repo="stranske/Orchestrator", ts="2026-10-10T00:00:00Z")
    park_run("offload:gemini:316", target=target, ts="2026-11-12T09:30:00Z")
    park_round(
        brain,
        park_item("triage:converge", target=target),
        at="2026-11-12T10:00:00Z",
        before="2026-11-12T09:00:00Z",
    )
    implemented("durable", pr=200, repo="stranske/Orchestrator", ts="2026-11-14T00:00:00Z")
    issue = fate(
        prs=[
            ("stranske/Orchestrator#100", True, "2026-10-10T00:00:00Z"),
            ("stranske/Orchestrator#200", True, "2026-11-14T00:00:00Z"),
        ],
        closed=["2026-10-10T00:00:00Z", "2026-11-15T00:00:00Z"],
        reopened=["2026-10-11T00:00:00Z"],
    )
    issue["closedAt"] = "2026-11-15T00:00:00Z"
    out = ro.label(now=NOW, _gh=github({target: issue}))
    assert out["park_pass:triage:converge"] == 1
    verdict, durability, _fclass, notes = outcome("offload:gemini:316")
    assert (verdict, durability) == ("PASS", "durable")
    assert "#200" in notes and "#100" not in notes


def test_a_converge_closed_not_planned_is_a_fail(brain):
    park_run("offload:gemini:311")
    park_round(brain, park_item("triage:converge"))
    ro.label(now=NOW, _gh=github({PARKED: fate(reason="NOT_PLANNED")}))
    assert outcome("offload:gemini:311")[:2] == ("FAIL", "abandoned")


def test_a_converge_closed_with_no_pr_has_no_rule_and_keeps_it_without_a_new_read(brain):
    park_run("offload:gemini:312")
    park_round(brain, park_item("triage:converge"))
    ro.label(now=NOW, _gh=github({PARKED: fate()}))
    assert outcome("offload:gemini:312")[2] == feedback.NO_OUTCOME_RULE
    assert "converge_closed_without_merge" in outcome("offload:gemini:312")[3]
    again = ro.label(now=NOW, _gh=github({}))  # GitHub silent: the row is carried, never cleared
    assert again.get("no_rule_cleared", 0) == 0
    assert "converge_closed_without_merge" in outcome("offload:gemini:312")[3]


@pytest.mark.parametrize(
    "action,kind,reason",
    [
        ("triage:evidence", "triage", "park_triage_cause:evidence"),
        ("triage:owner", "triage", "park_triage_cause:owner"),
        ("collect:not_met", "collect", "collect_answer:not_met"),
        ("collect:cannot", "collect", "collect_answer:cannot"),
        ("collect:unparsed", "collect", "collect_unusable:unparsed"),
        ("host:not_met", "host", "host_answer:not_met"),
    ],
)
def test_an_answer_no_fact_can_grade_has_no_rule_with_its_reason(brain, action, kind, reason):
    park_run("offload:gemini:320", kind)
    park_round(brain, park_item(action))
    out = ro.label(now=NOW, _gh=github({}))
    assert out["no_rule_written"] == 1
    verdict, durability, fclass, notes = outcome("offload:gemini:320")
    assert (verdict, fclass) == (None, feedback.NO_OUTCOME_RULE)
    assert notes.startswith(ro.NOTE_PREFIX + reason + " on stranske/Workflows#70")


def test_two_answers_on_one_issue_in_one_round_each_keep_their_own_run(brain):
    # 2026-11/12, seven times: `host`, the host run fails, the judge is asked again -> `owner`.
    park_run("offload:codex:330", ts="2026-11-15T09:20:00Z")
    park_run("offload:codex:331", "host", agent="codex", ts="2026-11-15T09:25:00Z")
    park_run("offload:codex:332", ts="2026-11-15T09:40:00Z")
    park_round(brain, park_item("triage:host"), park_item("host:cannot"), park_item("triage:owner"))
    out = ro.label(now=NOW, _gh=github({}))
    assert out.get("park_conflict", 0) == 0
    assert "park_triage_cause:host" in outcome("offload:codex:330")[3]
    assert "host_answer:cannot" in outcome("offload:codex:331")[3]
    assert "park_triage_cause:owner" in outcome("offload:codex:332")[3]


def test_a_named_run_id_wins_and_one_on_another_subject_is_refused(brain):
    park_run("offload:gemini:340", ts="2026-11-15T09:20:00Z")
    park_run("offload:gemini:341", ts="2026-11-15T09:40:00Z")  # a later re-judge, not the one named
    park_run("offload:gemini:342", target="stranske/Workflows#71")
    park_round(
        brain,
        park_item("triage:evidence", run_id="offload:gemini:340"),
        park_item("triage:owner", target="stranske/Workflows#72", run_id="offload:gemini:342"),
    )
    out = ro.label(now=NOW, _gh=github({}))
    assert "park_triage_cause:evidence" in outcome("offload:gemini:340")[3]
    assert out["park_run_mismatch"] == 1
    assert "park_triage_cause" not in str(outcome("offload:gemini:342"))


def test_a_collector_run_no_round_item_names_has_no_rule_after_the_window(brain):
    park_run("offload:codex:350", "collect", agent="codex", ts="2026-11-20T00:00:00Z")
    park_run("offload:codex:351", "collect", agent="codex", ts="2026-11-27T11:00:00Z")
    out = ro.label(now=NOW, _gh=github({}))
    assert "park_no_round_item:collect" in outcome("offload:codex:350")[3]
    assert outcome("offload:codex:351") is None and out["park_unrecorded_in_window"] == 1


def test_the_park_line_prints_zero(brain):
    line = ro.park_line(Counter())
    assert "park triage graded 0 this pass" in line and "waiting 0" in line


def test_a_run_beside_the_seats_directory_is_never_paired_with_a_decision(brain):
    dry = ro.closer_state() / "scratch" / "triage-dry"
    feedback.record_run(
        "offload:codex:360",
        "offload:" + str(dry),
        "review",
        "codex",
        mode="offload",
        routing_metadata={"subject_id": "park-triage:" + PARKED},
    )
    with feedback._conn() as c:
        c.execute(
            "UPDATE runs SET ts=? WHERE run_id='offload:codex:360'",
            (ts_of("2026-11-15T09:30:00Z"),),
        )
    park_round(brain, park_item("triage:obsolete"))
    out = ro.label(now=NOW, _gh=github({PARKED: fate(reason="NOT_PLANNED")}))
    assert out["park_unattributed"] == 1 and out.get("park_pass:triage:obsolete", 0) == 0
    assert outcome("offload:codex:360")[2] == feedback.NON_PRODUCTION_RUN
