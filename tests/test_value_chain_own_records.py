"""Own-record readers and the test-event filter (owner decision F1, 2026-12-21).

The measurement-integrity program rebuilt every value-chain row from the capability's own records.
Where the generic column was wrong, the row now reads the record the capability itself keeps, and
the generic count stays beside it. Every assertion here is on a COUNT, never on truthiness: a
measured zero must print 0 and an unread source must print None, never the same sentinel.
"""

import json
import sqlite3

import capabilities
import feedback
import value_chain_monitor as monitor

NOW = 1_800_000_000
IN = NOW - 3600
OLD = NOW - (monitor.WINDOW_DAYS + 5) * 86400


# --- test events in the live ledger -------------------------------------------------------------


def test_each_test_marker_is_recognised_and_production_events_are_not():
    marked = [
        {"ref": "new-evaluation", "type": "invocation"},
        {"ref": "experiment:new-evaluation", "type": "outcome"},
        {"ref": "test-manual", "type": "invocation"},
        {"ref": "o/r#5", "type": "invocation"},
        {"ref": "owner/repo#12", "type": "invocation"},
        {"ref": "x", "type": "match", "metadata": {"repo": "owner/repo"}},
        {
            "ref": "stranske/Orchestrator#1",
            "metadata": {"spec_path": "/var/folders/qm/abc/T/merge-guard-8zmq/o__r__5.json"},
        },
    ]
    production = [
        {"ref": "stranske/Orchestrator#1632", "type": "invocation"},
        {"ref": "switch_review.review", "type": "invocation"},
        {"ref": "evaluation-new", "type": "invocation", "metadata": {"repo": "stranske/Ready"}},
        {"ref": "adversarial.main", "metadata": None},
    ]
    assert [monitor.is_test_marked(e) for e in marked] == [True] * len(marked)
    assert [monitor.is_test_marked(e) for e in production] == [False] * len(production)


def _ledger_with(tmp_path, cid, events):
    ledger = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "generated"}, path=ledger)
    data = json.loads(ledger.read_text())
    data["capabilities"][cid]["event_history"] = events
    ledger.write_text(json.dumps(data))
    return ledger


def test_marked_test_events_are_excluded_from_every_column_and_counted_beside_the_row(tmp_path):
    events = [
        {"type": "invocation", "ref": "new-evaluation", "timestamp": IN},
        {"type": "success", "ref": "new-evaluation", "timestamp": IN},
        {"type": "invocation", "ref": "o/r#5", "timestamp": IN},
        {"type": "invocation", "ref": "real-run", "timestamp": IN},
        {"type": "invocation", "ref": "new-evaluation", "timestamp": OLD},  # outside the window
    ]
    ledger = _ledger_with(tmp_path, "testgen-lane", events)
    section = monitor.report(now=NOW, path=ledger, inputs={"edges": []})
    row = next(r for r in section["rows"] if r["capability"] == "testgen-lane")
    assert row["invocation_count"] == 1
    assert row["test_events_excluded"] == 3
    assert any(
        "testgen-lane:" in line and "test events excluded 3" in line
        for line in monitor.format_lines(section)
    )


def test_a_marked_event_reaches_no_ledger_reader_and_the_ledger_is_unchanged(tmp_path):
    """research-scheduler's acted_on reads success refs from the ledger; a marked one that names a
    scored experiment must not count there either (the row and the acted-on index use one view)."""
    events = [
        {"type": "success", "ref": "new-evaluation", "timestamp": IN},
        {"type": "success", "ref": "exp-real", "timestamp": IN},
    ]
    ledger = _ledger_with(tmp_path, "research-scheduler", events)
    before = ledger.read_text()
    scored = {"new-evaluation": {"under_observed": True}, "exp-real": {"under_observed": True}}
    section = monitor.report(
        now=NOW, path=ledger, inputs={"edges": [], "scored_experiments": scored}
    )
    row = next(r for r in section["rows"] if r["capability"] == "research-scheduler")
    assert (row["acted_on"], row["outcome_success"]) == (1, 1)
    assert ledger.read_text() == before
    view = monitor.production_ledger(json.loads(before)["capabilities"])
    assert [e["ref"] for e in view["research-scheduler"]["event_history"]] == ["exp-real"]


def test_replaced_generic_counts_stay_beside_the_row(tmp_path):
    ledger = _ledger_with(tmp_path, "adversarial-review", [])
    chain = {**dict.fromkeys(monitor.ADVERSARIAL_FOLLOWUP_FIELDS, 0), "followups_filed": 2}
    inputs = {"edges": [], "adversarial_followups": chain}
    row = next(
        r
        for r in monitor.report(now=NOW, path=ledger, inputs=inputs)["rows"]
        if r["capability"] == "adversarial-review"
    )
    assert "generic acted_on 0, not counted" in row["acted_on_scope"]
    assert "generic success 0, not counted" in row["success_scope"]


def test_a_row_with_no_test_events_carries_no_count(tmp_path):
    ledger = _ledger_with(
        tmp_path, "testgen-lane", [{"type": "invocation", "ref": "real", "timestamp": IN}]
    )
    row = next(
        r
        for r in monitor.report(now=NOW, path=ledger, inputs={"edges": []})["rows"]
        if r["capability"] == "testgen-lane"
    )
    assert row["invocation_count"] == 1 and "test_events_excluded" not in row


# --- Brain own-record invocation counts ---------------------------------------------------------


def test_brain_populations_read_adversarial_and_agy_invocations_from_their_own_records(tmp_path):
    con = sqlite3.connect(tmp_path / "b.db")
    con.executescript("""
        CREATE TABLE completion_events (
            run_id TEXT, producer TEXT, validation_status TEXT, status TEXT, created_ts INTEGER
        );
        CREATE TABLE influence_edges (
            capability_id TEXT, target_run_id TEXT, accepted INTEGER, created_ts INTEGER
        );
        """)
    con.executemany(
        "INSERT INTO completion_events VALUES (?,?,?,?,?)",
        [
            ("p1", "adversarial", "accepted", "pass", IN),
            ("p1", "adversarial", "accepted", "pass", IN),  # one panel, two events
            ("p2", "adversarial", "accepted", "inconclusive", IN),  # ran, no verdict
            ("p3", "adversarial", "accepted", "fail", OLD),
            ("x1", "dispatcher", "accepted", "pass", IN),
        ],
    )
    con.executemany(
        "INSERT INTO influence_edges VALUES (?,?,?,?)",
        [
            ("agy-runtime-isolation", "g1", 1, IN),
            ("agy-runtime-isolation", "g1", 1, IN),
            ("agy-runtime-isolation", "g2", 0, IN),  # not accepted
            ("agy-runtime-isolation", "g3", 1, OLD),
        ],
    )
    got = monitor._brain_populations(con, NOW - monitor.WINDOW_DAYS * 86400, NOW)
    assert got["adversarial-review"]["invocation_count"] == 2
    assert got["adversarial-review"]["usable"] == 1  # p1 only: an inconclusive panel is no verdict
    assert got["agy-runtime-isolation"]["invocation_count"] == 1
    assert "invocation_scope" in got["agy-runtime-isolation"]


def test_an_unread_brain_leaves_own_record_invocations_unmeasured(tmp_path):
    con = sqlite3.connect(tmp_path / "empty.db")
    got = monitor._brain_populations(con, 0, NOW)
    assert got["adversarial-review"]["invocation_count"] is None
    assert got["agy-runtime-isolation"]["invocation_count"] is None


def test_report_replaces_the_ledger_invocation_with_the_own_record_and_keeps_it_beside(tmp_path):
    ledger = _ledger_with(
        tmp_path,
        "adversarial-review",
        [{"type": "invocation", "ref": "adversarial.main", "timestamp": IN}] * 3,
    )
    inputs = {
        "edges": [],
        "populations": {
            "adversarial-review": {
                "demand": 10,
                "invocation_count": 7,
                "invocation_scope": "panel runs",
            }
        },
    }
    row = next(
        r
        for r in monitor.report(now=NOW, path=ledger, inputs=inputs)["rows"]
        if r["capability"] == "adversarial-review"
    )
    assert row["invocation_count"] == 7
    assert "ledger invocation events 3, not counted" in row["invocation_scope"]


def test_store_populations_count_runs_not_days(tmp_path):
    db = tmp_path / "brain.db"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE runs (run_id TEXT, ts INTEGER);
        CREATE TABLE completion_events (run_id TEXT, created_ts INTEGER, validation_status TEXT);
        """)
    con.executemany("INSERT INTO runs VALUES (?, ?)", [("r1", IN), ("r2", IN)])
    con.executemany(
        "INSERT INTO completion_events VALUES (?, ?, ?)",
        [("r1", IN, "accepted"), ("r2", IN, "rejected")],
    )
    con.commit()
    con.close()
    runs = {"start": {"r1", "r2", "r3"}, "complete": {"r1", "r2", "r3"}, "torn": set()}
    got = monitor._store_populations(db, NOW, runs)
    store, lineage = got[monitor.FEEDBACK_STORE_CAPABILITY], got[monitor.LINEAGE_CAPABILITY]
    assert store["invocation_count"] == 2  # two of three started runs written
    assert lineage["invocation_count"] == 2  # a rejected event was still written
    assert lineage["usable"] == 1  # only the accepted one is lineage
    unread = monitor._store_populations(tmp_path / "nope" / "x.db", NOW, runs)
    assert unread[monitor.FEEDBACK_STORE_CAPABILITY]["invocation_count"] is None
    absent = monitor._store_populations(db, NOW, None)
    assert absent[monitor.LINEAGE_CAPABILITY]["invocation_count"] is None


# --- abcd-experiment launches -------------------------------------------------------------------


def test_abcd_launches_count_launched_and_evaluated_experiments(tmp_path):
    def exp(name, launched, evaluated):
        d = tmp_path / name
        d.mkdir()
        (d / "meta.json").write_text(json.dumps({"launched_ts": launched}))
        if evaluated:
            (d / "eval-maps.json").write_text("{}")

    exp("a", IN, True)
    exp("b", IN, False)
    exp("c", OLD, True)
    (tmp_path / "not-an-experiment").mkdir()
    assert monitor._abcd_launches(NOW, tmp_path) == (2, 1)
    assert monitor._abcd_launches(NOW, tmp_path / "absent") is None
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "meta.json").write_text("{not json")
    assert monitor._abcd_launches(NOW, tmp_path) is None  # an unread entry may be a launch


def test_abcd_launches_in_an_empty_directory_are_a_measured_zero(tmp_path):
    assert monitor._abcd_launches(NOW, tmp_path) == (0, 0)


# --- adversarial-review's follow-up chain ------------------------------------------------------


def _panel(folder, key, recorded_at, followup=None):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{key}.json").write_text(json.dumps({"recorded_at": recorded_at}))
    if followup is not None:
        (folder / f"{key}.followup.json").write_text(json.dumps(followup))


def test_followups_are_read_for_panels_recorded_in_the_window(tmp_path):
    folder = tmp_path / "adversarial-panels"
    _panel(folder, "k1", IN, {"repo": "stranske/Orchestrator", "issue": 10})
    _panel(folder, "k2", IN, {"repo": "stranske/Workflows", "issue": 20})
    _panel(folder, "k3", OLD, {"repo": "stranske/Orchestrator", "issue": 30})
    _panel(folder, "k4", IN, {"repo": "stranske/Orchestrator", "issue": None})  # create pending
    _panel(folder, "k5", IN)  # a PASS panel files no follow-up
    got = monitor.adversarial_followups(NOW, tmp_path)
    assert sorted(got) == [("stranske/Orchestrator", 10), ("stranske/Workflows", 20)]
    assert monitor.adversarial_followups(NOW, tmp_path / "absent") == []  # none ever recorded
    (folder / "k6.json").write_text(json.dumps({"recorded_at": IN}))
    (folder / "k6.followup.json").write_text("{torn")
    assert monitor.adversarial_followups(NOW, tmp_path) is None


def _gh(closing):
    """A gh stand-in answering the batched closing-PR query from {(repo, issue): [(pr, merged)]}."""
    calls = []

    def run(args):
        calls.append(args)
        query = args[-1]
        repo = None
        for r, _n in closing:
            owner, name = r.split("/")
            if f'owner:"{owner}",name:"{name}"' in query:
                repo = r
        body = {
            f"i{n}": {
                "closedByPullRequestsReferences": {
                    "nodes": [{"number": pr, "merged": merged} for pr, merged in prs]
                }
            }
            for (r, n), prs in closing.items()
            if r == repo and f"i{n}:issue(" in query
        }
        return True, json.dumps({"data": {"repository": body}}), ""

    run.calls = calls
    return run


def _outcomes(db, rows, runs=()):
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE outcomes ("
        "run_id TEXT PRIMARY KEY, adjudicated_verdict TEXT, verifier_verdict TEXT, "
        "durability TEXT, merged INTEGER, failure_class TEXT)"
    )
    con.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, target TEXT)")
    normalized = [(r[0], "PASS", None, r[1], 1, None) if len(r) == 2 else r for r in rows]
    con.executemany("INSERT INTO outcomes VALUES (?, ?, ?, ?, ?, ?)", normalized)
    con.executemany("INSERT INTO runs VALUES (?, ?)", runs)
    con.commit()
    con.close()


def test_the_followup_chain_counts_fixes_and_their_durability(tmp_path):
    repo = "stranske/Orchestrator"
    under = "acme/my_repo"
    followups = [(repo, n) for n in range(1, 8)] + [(under, 8)]
    gh = _gh(
        {
            (repo, 7): [(107, True)],  # durable fix delivered by a LOCAL dispatcher run
            (under, 8): [(108, True)],  # only acme/my-repo#108 has a row: `_` is no wildcard
            (repo, 1): [(101, True)],  # durable fix
            (repo, 2): [(102, True)],  # awaiting the sweep
            (repo, 3): [(103, True)],  # broke later
            (repo, 4): [(104, True)],  # no Brain run on the fix
            (repo, 5): [(105, False)],  # closed unmerged: not acted on
            (repo, 6): [],  # no fix yet
        }
    )
    db = tmp_path / "brain.db"
    _outcomes(
        db,
        [
            (f"keepalive:{repo}#101:codex", "durable"),
            (f"keepalive:{repo}#102:cursor", "pending"),
            (f"keepalive:{repo}#103:codex", "broke_later"),
            (f"keepalive:{repo}#1010:codex", "durable"),  # #1010 must not match #101's pattern
            ("stranske__Orchestrator_107-codex-1", "durable"),
            ("keepalive:acme/my-repo#108:codex", "broke_later"),  # another repo's verdict
        ],
        runs=[("stranske__Orchestrator_107-codex-1", f"{repo}#107")],
    )
    got = monitor.adversarial_followup_chain(followups, gh, db)
    assert got["followups_filed"] == 8
    assert got["acted_on"] == 6
    assert (got["outcome"], got["outcome_success"]) == (3, 2)
    assert got["outcome_awaiting_sweep"] == 1
    assert got["outcome_unrecorded"] == 2
    assert len(gh.calls) == 2  # one batched query per repository


def test_an_unread_followup_chain_is_unmeasured_never_zero(tmp_path):
    db = tmp_path / "brain.db"
    _outcomes(db, [])
    unread_files = monitor.adversarial_followup_chain(None, _gh({}), db)
    assert set(unread_files.values()) == {None}
    failing = monitor.adversarial_followup_chain(
        [("stranske/Orchestrator", 1)], lambda args: (False, "", "boom"), db
    )
    assert failing["followups_filed"] == 1 and failing["acted_on"] is None
    no_github = monitor.adversarial_followup_chain([("stranske/Orchestrator", 1)], None, db)
    assert no_github["acted_on"] is None


def test_no_followups_in_the_window_is_a_measured_zero(tmp_path):
    db = tmp_path / "brain.db"
    _outcomes(db, [])
    got = monitor.adversarial_followup_chain([], _gh({}), db)
    assert (got["followups_filed"], got["acted_on"], got["outcome_success"]) == (0, 0, 0)


def test_report_reads_adversarial_acted_on_from_its_declared_consumer(tmp_path):
    ledger = _ledger_with(tmp_path, "adversarial-review", [])
    chain = {
        **dict.fromkeys(monitor.ADVERSARIAL_FOLLOWUP_FIELDS, 0),
        "followups_filed": 33,
        "acted_on": 31,
        "outcome": 21,
        "outcome_awaiting_sweep": 8,
        "outcome_excluded": 2,
        "outcome_success": 18,
    }
    inputs = {
        "edges": [],
        "adversarial_followups": chain,
        "populations": {
            "adversarial-review": {"demand": 147, "invocation_count": 59, "usable": 57}
        },
    }
    section = monitor.report(now=NOW, path=ledger, inputs=inputs)
    row = next(r for r in section["rows"] if r["capability"] == "adversarial-review")
    assert (row["invocation_count"], row["acted_on"], row["outcome_success"]) == (59, 31, 18)
    assert row["first_break"] == "works"
    line = next(x for x in monitor.format_lines(section) if x.startswith("  adversarial-review:"))
    assert (
        "acted_on 31 (follow-ups of BLOCKED panels closed by a merged fix PR, of 33 filed;" in line
    )


def test_followup_chain_uses_canonical_classifier_for_verdicts_exclusions_and_null_durability(
    tmp_path,
):
    repo = "stranske/Orchestrator"
    followups = [(repo, n) for n in range(1, 13)]
    gh = _gh({(repo, n): [(100 + n, True)] for n in range(1, 13)})
    db = tmp_path / "brain.db"
    _outcomes(
        db,
        [
            # 1: merged durable PASS but verifier NON_PASS -> terminal non-success, not durable success
            (f"keepalive:{repo}#101:codex", "PASS", "NON_PASS", "durable", 1, None),
            # 2: durable with excluded failure_class unattributed_delegation -> excluded
            (
                f"keepalive:{repo}#102:codex",
                "PASS",
                "PASS",
                "durable",
                1,
                feedback.UNATTRIBUTED_DELEGATION,
            ),
            # 3: durable with excluded failure_class carried_by_other_pr -> excluded
            (
                f"keepalive:{repo}#103:codex",
                "PASS",
                "PASS",
                "durable",
                1,
                feedback.CARRIED_BY_OTHER_PR,
            ),
            # 4: transient_infra with pending durability -> excluded, not awaiting_sweep
            (f"keepalive:{repo}#104:codex", None, None, "pending", 0, "transient_infra"),
            # 5: unattributed_delegation with NULL durability -> excluded, not awaiting_sweep
            (
                f"keepalive:{repo}#105:codex",
                None,
                None,
                None,
                0,
                feedback.UNATTRIBUTED_DELEGATION,
            ),
            # 6: failed unmerged run with NULL durability -> terminal non-success, not awaiting_sweep
            ("local-failed-106", "FAIL", None, None, 0, None),
            # 7: unmerged non-failed run with NULL durability -> open, not awaiting_sweep
            ("local-open-107", None, None, None, 0, None),
            # 8: unmerged row with durability='durable' -> terminal non-success, not durable success
            ("local-unmerged-108", "PASS", "PASS", "durable", 0, None),
            # 9: sweep unjudgeable close with broke_later_unchecked -> excluded
            (
                f"keepalive:{repo}#109:codex",
                "PASS",
                None,
                feedback.DURABILITY_UNJUDGEABLE,
                1,
                feedback.BROKE_LATER_UNCHECKED,
            ),
            # 10: verified durable merged fix -> outcome + outcome_success
            (f"keepalive:{repo}#110:codex", "PASS", "PASS", "durable", 1, None),
            # 11: excluded sibling + merged pending run -> awaiting_sweep (will still resolve)
            ("local-infra-111", None, None, "pending", 0, "transient_infra"),
            (f"keepalive:{repo}#111:codex", "PASS", None, "pending", 1, None),
            # 12: excluded/NON_PASS sibling + genuine durable run -> outcome + outcome_success
            (f"keepalive:{repo}#112:codex", "PASS", "NON_PASS", "durable", 1, None),
            ("local-durable-112", "PASS", "PASS", "durable", 1, None),
        ],
        runs=[
            ("local-failed-106", f"{repo}#106"),
            ("local-open-107", f"{repo}#107"),
            ("local-unmerged-108", f"{repo}#108"),
            ("local-infra-111", f"{repo}#111"),
            ("local-durable-112", f"{repo}#112"),
        ],
    )
    got = monitor.adversarial_followup_chain(followups, gh, db)
    assert got == {
        "followups_filed": 12,
        "acted_on": 12,
        "outcome": 5,
        "outcome_excluded": 5,
        "outcome_awaiting_sweep": 1,
        "outcome_no_merge": 0,
        "outcome_open": 1,
        "outcome_unrecorded": 0,
        "outcome_success": 2,
    }


def test_followup_chain_first_break_reflects_excluded_and_non_pass_outcomes(tmp_path):
    repo = "stranske/Orchestrator"
    ledger = _ledger_with(tmp_path, "adversarial-review", [])

    def report_row(db_name, outcome_rows):
        db = tmp_path / db_name
        _outcomes(db, outcome_rows)
        followups = [(repo, idx + 1) for idx in range(len(outcome_rows))]
        gh = _gh({(repo, idx + 1): [(200 + idx + 1, True)] for idx in range(len(outcome_rows))})
        chain = monitor.adversarial_followup_chain(followups, gh, db)
        inputs = {
            "edges": [],
            "adversarial_followups": chain,
            "populations": {
                "adversarial-review": {"demand": 10, "invocation_count": 5, "usable": 4}
            },
        }
        section = monitor.report(now=NOW, path=ledger, inputs=inputs)
        return next(r for r in section["rows"] if r["capability"] == "adversarial-review")

    excluded_pending = report_row(
        "excluded_pending.db",
        [
            (f"keepalive:{repo}#201:codex", None, None, "pending", 0, "transient_infra"),
            (
                f"keepalive:{repo}#202:codex",
                None,
                None,
                None,
                0,
                feedback.UNATTRIBUTED_DELEGATION,
            ),
        ],
    )
    assert (
        excluded_pending["outcome"],
        excluded_pending["outcome_awaiting_sweep"],
        excluded_pending["outcome_excluded"],
    ) == (0, 0, 2)
    assert excluded_pending["first_break"] == "outcome_excluded"

    excluded_durable = report_row(
        "excluded_durable.db",
        [
            (
                f"keepalive:{repo}#201:codex",
                "PASS",
                "PASS",
                "durable",
                1,
                feedback.CARRIED_BY_OTHER_PR,
            ),
        ],
    )
    assert (
        excluded_durable["outcome"],
        excluded_durable["outcome_success"],
        excluded_durable["outcome_excluded"],
    ) == (0, 0, 1)
    assert excluded_durable["first_break"] == "outcome_excluded"

    non_pass_durable = report_row(
        "non_pass_durable.db",
        [
            (f"keepalive:{repo}#201:codex", "PASS", "NON_PASS", "durable", 1, None),
        ],
    )
    assert (non_pass_durable["outcome"], non_pass_durable["outcome_success"]) == (1, 0)
    assert non_pass_durable["first_break"] == "no_success"


def test_followup_chain_awaits_sweep_when_merged_run_is_pending_alongside_earlier_failure(tmp_path):
    repo = "stranske/Orchestrator"
    followups = [(repo, 1), (repo, 2)]
    gh = _gh({(repo, 1): [(301, True)], (repo, 2): [(302, True)]})
    db = tmp_path / "brain.db"
    _outcomes(
        db,
        [
            # 1: earlier failed unmerged local round + later merged keepalive run still awaiting sweep
            ("local-failed-301", "FAIL", None, None, 0, None),
            (f"keepalive:{repo}#301:codex", "PASS", "PASS", "pending", 1, None),
            # 2: NON_PASS durable sibling + another merged run still awaiting sweep
            (f"keepalive:{repo}#302:cursor", "PASS", "NON_PASS", "durable", 1, None),
            ("local-pending-302", "PASS", "PASS", "pending", 1, None),
        ],
        runs=[
            ("local-failed-301", f"{repo}#301"),
            ("local-pending-302", f"{repo}#302"),
        ],
    )
    got = monitor.adversarial_followup_chain(followups, gh, db)
    assert got == {
        "followups_filed": 2,
        "acted_on": 2,
        "outcome": 0,
        "outcome_excluded": 0,
        "outcome_awaiting_sweep": 2,
        "outcome_no_merge": 0,
        "outcome_open": 0,
        "outcome_unrecorded": 0,
        "outcome_success": 0,
    }
