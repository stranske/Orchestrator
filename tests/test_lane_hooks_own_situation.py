"""Own-situation coverage rows (2026-12-09): thompson-hybrid-routing, docs-drift-fix-agent and
adversarial-review are measured in their own situation, not reported `unbound` forever.

Latched-gate question 4 for every count added here: each test renders the ZERO case and asserts the
specific missing step it prints, and an unread source prints `unmeasured`, never 0."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import exploration_review
import feedback
import lane_hooks as lh
import value_chain_monitor as vcm

NOW = int(datetime(2026, 12, 9, 12, tzinfo=timezone.utc).timestamp())
SINCE = NOW - vcm.WINDOW_DAYS * 86400
MARKER = "<!-- docs-drift-finding:410058e90c7e050f -->"


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _issue(number, *, age_days=1, state="OPEN", body=MARKER, prs=()):
    return {
        "number": number,
        "createdAt": _iso(NOW - age_days * 86400),
        "state": state,
        "body": body,
        "closedByPullRequestsReferences": {"nodes": list(prs)},
    }


def _gh(runs, issues, *, fail=None):
    """A stub `gh`: the Maint 87 runs listing, then one GraphQL issue page."""

    def gh(args):
        if fail and fail in " ".join(args):
            return False, "", "unmeasured: stub"
        if "graphql" in args:
            page = {"nodes": issues, "pageInfo": {"hasNextPage": False, "endCursor": None}}
            return True, json.dumps({"data": {"repository": {"issues": page}}}), ""
        listed = [{"created_at": _iso(NOW - 3600 * (i + 1))} for i in range(runs)]
        return True, json.dumps({"total_count": runs, "workflow_runs": listed}), ""

    return gh


# ---- the table and the coverage rows ------------------------------------------------------------


def test_the_own_situation_table_is_data_over_lane_fit_capabilities():
    assert set(lh.OWN_SITUATION) == {
        "partitioned-review",
        "thompson-hybrid-routing",
        "docs-drift-fix-agent",
        "adversarial-review",
        "codemod-campaign",
    }
    assert set(lh.OWN_SITUATION) <= set(lh.LANE_FIT)
    assert "role-adjudicator" not in lh.OWN_SITUATION  # left unbound: it needs a repair first


def test_an_own_row_is_hooked_only_once_its_rule_is_met_and_every_zero_names_its_step():
    own = {
        "thompson-hybrid-routing": lambda: {
            "source": "draws",
            "counts": {"epsilon-greedy": 1, "thompson-hybrid": 0},
            "stops_at": "no_draw:thompson-hybrid",
        },
        "docs-drift-fix-agent": lambda: {
            "source": "chain",
            "counts": {"issues filed": 1},
            "stops_at": "",
        },
        "adversarial-review": lambda: {
            "source": "verdicts",
            "counts": {"verdicts": None},
            "stops_at": "unmeasured",
        },
    }
    out = lh.coverage(ledger={}, hooks={}, own=own)
    rows = {r["capability"]: r for r in out["rows"]}
    assert rows["docs-drift-fix-agent"]["situation"] == "own"
    assert (out["hooked"], out["wired"], out["own_situation"]) == (1, 2, 3)
    text = "\n".join(lh.format_coverage(out))
    assert "docs-drift-fix-agent: own_situation; chain: issues filed 1; hooked" in text
    assert (
        "thompson-hybrid-routing: own_situation; draws: epsilon-greedy 1, thompson-hybrid 0; "
        in text
    )
    assert "stops at no_draw:thompson-hybrid" in text
    assert (
        "adversarial-review: own_situation; verdicts: verdicts unmeasured; stops at unmeasured"
        in text
    )
    assert "role-adjudicator: unbound" in text
    assert text.startswith(f"hooked: 1 of {len(lh.LANE_FIT)}")


def test_a_reader_that_raises_is_unmeasured_and_counted_nowhere():
    def boom():
        raise RuntimeError("no brain")

    out = lh.coverage(ledger={}, hooks={}, own={"docs-drift-fix-agent": boom})
    row = next(r for r in out["rows"] if r["capability"] == "docs-drift-fix-agent")
    assert row["stops_at"] == "unmeasured" and row["counts"] == {}
    assert (out["hooked"], out["wired"]) == (0, 0)
    assert "reader failed (RuntimeError): -; stops at unmeasured" in "\n".join(
        lh.format_coverage(out)
    )


def test_the_json_names_an_own_rows_missing_step(monkeypatch, capsys):
    monkeypatch.setattr(
        lh,
        "OWN_SITUATION",
        {"docs-drift-fix-agent": lambda: {"source": "s", "counts": {}, "stops_at": "no_run"}},
    )
    monkeypatch.setattr(lh, "bound_hooks", lambda: {})
    monkeypatch.setattr(lh.capabilities, "load_declared", lambda _p: {})
    assert lh.main(["coverage", "--json"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert {"capability": "docs-drift-fix-agent", "first_missing_step": "no_run"} in got["missing"]


# ---- docs-drift-fix-agent: Maint 87's repair-issue chain ----------------------------------------


def test_docs_drift_chain_counts_each_step_and_ignores_unmarked_and_old_issues():
    issues = [
        _issue(5, prs=[{"number": 50, "state": "OPEN", "merged": False}]),
        _issue(4, state="CLOSED", prs=[{"number": 40, "state": "MERGED", "merged": True}]),
        _issue(3, prs=[{"number": 30, "state": "CLOSED", "merged": False}]),
        _issue(2),
        _issue(9, body="a documentation issue someone else filed"),
        _issue(1, age_days=vcm.WINDOW_DAYS + 1, state="CLOSED"),
    ]
    chain = vcm.docs_drift_chain(_gh(3, issues), SINCE, NOW)
    assert chain == {
        "runs": 3,
        "filed": 4,
        "acted_on": 3,
        "outcome": 1,
        "outcome_no_merge": 1,
        "outcome_open": 1,
        "outcome_success": 1,
    }


def test_the_legacy_batch_marker_counts_too():
    legacy = "<!-- docs-drift-fix-agent:0123456789abcdef -->"
    assert vcm.docs_drift_chain(_gh(1, [_issue(7, body=legacy)]), SINCE, NOW)["filed"] == 1


def test_the_fleet_chain_sums_every_repo_and_is_unread_when_one_is(monkeypatch):
    """Owner decision 2026-12-25: repairs are filed in every repo, and the row must see them there."""
    asked = []

    def one(gh_fn, since, now, repo):
        asked.append((repo, since))
        filed = {"stranske/Trend_Model_Project": 2, "stranske/Unread": None}.get(repo, 1)
        return (
            None if filed is None else {**dict.fromkeys(vcm.DOCS_DRIFT_FIELDS, 0), "filed": filed}
        )

    monkeypatch.setattr(vcm, "docs_drift_chain", one)
    repos = ["stranske/Workflows", "stranske/Trend_Model_Project", "stranske/Ready"]
    start = vcm.DOCS_DRIFT_FLEET_SINCE - 30 * 86400
    got = vcm.docs_drift_fleet(None, start, start + 90 * 86400, repos)
    assert got["filed"] == 4 and got["runs"] == 0
    # A run elsewhere before the decision could file nothing: it is no situation.
    assert dict(asked) == {
        "stranske/Workflows": start,
        "stranske/Trend_Model_Project": vcm.DOCS_DRIFT_FLEET_SINCE,
        "stranske/Ready": vcm.DOCS_DRIFT_FLEET_SINCE,
    }
    assert vcm.docs_drift_fleet(None, start, start + 1, [*repos, "stranske/Unread"]) is None


def test_docs_drift_reader_names_the_step_at_each_zero_and_unmeasured_on_a_failed_read(monkeypatch):
    monkeypatch.setattr(lh, "FLEET_REPOS", ("Workflows",))
    assert lh._docs_drift_situation(_gh(0, []), NOW)["stops_at"] == "no_run"
    no_issue = lh._docs_drift_situation(_gh(2, []), NOW)
    assert no_issue["stops_at"] == "no_issue_filed"
    assert no_issue["counts"]["Maint 87 runs"] == 2 and no_issue["counts"]["issues filed"] == 0
    hooked = lh._docs_drift_situation(_gh(2, [_issue(5)]), NOW)
    assert hooked["stops_at"] == "" and hooked["counts"]["issues filed"] == 1
    for fail in ("graphql", "actions/workflows"):
        broken = lh._docs_drift_situation(_gh(2, [_issue(5)], fail=fail), NOW)
        assert broken["stops_at"] == "unmeasured"
        assert set(broken["counts"].values()) == {None}


def test_collect_inputs_reads_the_docs_drift_chain_only_when_workflows_is_in_repos(
    tmp_path, monkeypatch
):
    chain = dict.fromkeys(vcm.DOCS_DRIFT_FIELDS, 0)
    chain["runs"] = 1
    calls = []

    def track(*args, **_kwargs):
        calls.append(args[3])
        return chain

    monkeypatch.setattr(vcm, "docs_drift_fleet", track)
    db = tmp_path / "missing.db"
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "default.db")
    gh = lambda args: (True, "{}", "")  # noqa: E731
    out = vcm.collect_inputs(now=NOW, gh_fn=gh, repos=[], db=db)
    assert out["docs_drift"] is None
    assert calls == []
    assert "docs-drift chain unread" not in out["errors"]
    out2 = vcm.collect_inputs(now=NOW, gh_fn=gh, repos=["stranske/Workflows"], db=db)
    assert calls == [["stranske/Workflows"]]
    assert out2["docs_drift"] == chain


def test_the_value_chain_row_measures_docs_drift_demand_and_its_first_break(tmp_path):
    ledger = tmp_path / "capabilities.json"
    run = {"type": "invocation", "timestamp": NOW - 60, "ref": "stranske/Workflows:maint-87:1"}
    vcm.capabilities.register(
        vcm.DOCS_DRIFT_CAPABILITY, {"status": "wired", "event_history": [run]}, ledger
    )
    chain = vcm.docs_drift_chain(
        _gh(2, [_issue(5, prs=[{"number": 50, "state": "OPEN", "merged": False}])]), SINCE, NOW
    )
    rep = vcm.report(now=NOW, path=ledger, env={}, inputs={"docs_drift": chain, "edges": []})
    row = next(r for r in rep["rows"] if r["capability"] == vcm.DOCS_DRIFT_CAPABILITY)
    assert (row["situation_count"], row["usable"], row["acted_on"], row["outcome"]) == (2, 1, 1, 0)
    assert row["invocation_count"] == 1
    # The linked PR is still open, so the break is a wait (`no_outcome`), not a dead end.
    assert (row["outcome_open"], row["first_break"]) == (1, "no_outcome")
    unread = vcm.report(now=NOW, path=ledger, env={}, inputs={"docs_drift": None, "edges": []})
    line = next(x for x in vcm.format_lines(unread) if "docs-drift-fix-agent:" in x)
    assert "docs-drift-fix-agent: demand unmeasured" in line
    assert "usable unmeasured (docs-drift chain unread (GitHub))" in line


# ---- thompson-hybrid-routing: router exploration draws per arm ----------------------------------


def _evidence(**runs):
    rows = [{"mode": m, "runs": n, "outcome_runs": 0} for m, n in runs.items()]
    return {"mode_counts": rows, "exploration_runs": sum(runs.values())}


def test_thompson_reads_exploration_reviews_own_counter_and_window(monkeypatch):
    seen = []

    def counter(window_days, **_kwargs):
        seen.append(window_days)
        return _evidence(**{"epsilon-greedy": 1})

    monkeypatch.setattr(exploration_review, "_recorded_exploration_evidence", counter)
    got = lh._thompson_situation()
    window = exploration_review.RECORDED_EVIDENCE_WINDOW_DAYS
    assert seen == [window] and got["source"] == f"router exploration draws, {window}d"
    assert got["stops_at"] == "no_draw:thompson-hybrid"
    assert got["counts"]["epsilon-greedy"] == 1 and got["counts"]["thompson-hybrid"] == 0


def test_thompson_is_hooked_only_with_both_arms_and_unmeasured_on_a_brain_error(monkeypatch):
    cases = [
        (_evidence(), "no_draw:epsilon-greedy,thompson-hybrid"),
        (_evidence(**{"thompson-hybrid": 2}), "no_draw:epsilon-greedy"),
        (_evidence(**{"epsilon-greedy": 1, "thompson-hybrid": 1}), ""),
        ({**_evidence(), "evidence_error": "OperationalError: locked"}, "unmeasured"),
    ]
    for evidence, stops in cases:
        monkeypatch.setattr(vcm, "exploration_evidence", lambda _w, e=evidence: e)
        assert lh._thompson_situation()["stops_at"] == stops, evidence


def test_the_value_chain_counts_thompsons_situation_as_exploration_draws(tmp_path, monkeypatch):
    # Retired by owner decision 2026-12-22; this tests the mechanism on the row as it was.
    monkeypatch.delitem(vcm.capabilities.DECLARED_RETIREMENTS, vcm.THOMPSON_CAPABILITY)
    ledger = tmp_path / "capabilities.json"
    vcm.capabilities.register(vcm.THOMPSON_CAPABILITY, {"status": "shadow"}, ledger)
    for draws in (0, 3, None):
        rep = vcm.report(
            now=NOW, path=ledger, env={}, inputs={"exploration_draws": draws, "edges": []}
        )
        row = next(r for r in rep["rows"] if r["capability"] == vcm.THOMPSON_CAPABILITY)
        assert row["situation_count"] == draws
    zero = vcm.report(now=NOW, path=ledger, env={}, inputs={"exploration_draws": 0, "edges": []})
    row = next(r for r in zero["rows"] if r["capability"] == vcm.THOMPSON_CAPABILITY)
    assert vcm.first_break(row) == "no_situation"


def _seed_exploration_brain(db, monkeypatch, draws):
    with monkeypatch.context() as setup:
        setup.setattr(feedback, "DB_PATH", db)
        with closing(feedback._conn()) as conn, conn:
            for run_id, (ts, mode) in enumerate(draws):
                metadata = {
                    "source": "router_assignment",
                    "exploration": True,
                    "exploration_mode": mode,
                }
                conn.execute(
                    "INSERT INTO runs (run_id, ts, task_type, agent, routing_metadata) "
                    "VALUES (?, ?, 'implement', 'codex', ?)",
                    (str(run_id), ts, json.dumps(metadata)),
                )
                conn.execute(
                    "INSERT INTO outcomes (run_id, verifier_verdict) VALUES (?, 'PASS')",
                    (str(run_id),),
                )


def _collect_inputs(db):
    return vcm.collect_inputs(now=NOW, gh_fn=lambda _args: (True, "{}", ""), repos=[], db=db)


def test_collect_inputs_routes_exploration_draws_to_the_requested_brain(tmp_path, monkeypatch):
    db = tmp_path / "requested #1.db"
    default_db = tmp_path / "default.db"
    missing_db = tmp_path / "missing.db"
    _seed_exploration_brain(db, monkeypatch, [(NOW - 60, "epsilon-greedy")])
    _seed_exploration_brain(default_db, monkeypatch, [])
    monkeypatch.setattr(feedback, "DB_PATH", default_db)

    assert _collect_inputs(db)["exploration_draws"] == 1
    missing = _collect_inputs(missing_db)
    assert missing["exploration_draws"] is None
    assert "router exploration draws unread (Brain read failed)" in missing["errors"]
    assert not missing_db.exists()


def test_collect_inputs_excludes_draws_outside_its_historical_window(tmp_path, monkeypatch):
    db = tmp_path / "brain.db"
    draws = [(ts, "epsilon-greedy") for ts in (SINCE - 1, SINCE, NOW, NOW + 1)]
    _seed_exploration_brain(db, monkeypatch, draws)
    monkeypatch.setattr(feedback, "DB_PATH", db)

    assert _collect_inputs(db)["exploration_draws"] == 2


def test_coverage_reads_exploration_draws_with_a_read_only_connection(tmp_path, monkeypatch):
    db = tmp_path / "brain.db"
    since = NOW - exploration_review.RECORDED_EVIDENCE_WINDOW_DAYS * 86400
    draws = [(since, "epsilon-greedy"), (NOW, "thompson-hybrid"), (NOW + 1, "thompson-hybrid")]
    _seed_exploration_brain(db, monkeypatch, draws)
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setattr(exploration_review.time, "time", lambda: NOW)
    connect = sqlite3.connect

    def read_only_connect(database, **kwargs):
        assert database == db.as_uri() + "?mode=ro"
        assert kwargs.get("uri") is True
        return connect(database, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", read_only_connect)
    own = {vcm.THOMPSON_CAPABILITY: lh.OWN_SITUATION[vcm.THOMPSON_CAPABILITY]}
    rows = lh.coverage(ledger={}, hooks={}, own=own)["rows"]
    row = next(row for row in rows if row["capability"] == vcm.THOMPSON_CAPABILITY)
    assert row["stops_at"] == ""
    assert row["counts"] == {
        "epsilon-greedy": 1,
        "thompson-hybrid": 1,
        "epsilon-greedy judged": 1,
        "thompson-hybrid judged": 1,
    }


# ---- adversarial-review: verdicts against later ground truth ------------------------------------


def test_adversarial_reads_its_value_chain_row_and_names_each_zero():
    def row(**kw):
        base = {"invocation_count": 8, "acted_on": 2, "outcome": 2, "outcome_success": 2}
        return lambda _cid: {**base, **kw}

    assert lh._adversarial_situation(row())["stops_at"] == ""
    assert lh._adversarial_situation(row())["counts"] == {
        "verdicts": 8,
        "acted on": 2,
        "judged outcome": 2,
        "durable": 2,
    }
    assert lh._adversarial_situation(row(outcome=0))["stops_at"] == "no_judged_outcome"
    assert lh._adversarial_situation(row(invocation_count=0))["stops_at"] == "not_invoked"
    assert lh._adversarial_situation(row(acted_on=None))["stops_at"] == "unmeasured"
    assert lh._adversarial_situation(lambda _cid: None)["stops_at"] == "unmeasured"


def test_chain_row_is_the_weekly_reports_row(tmp_path, monkeypatch):
    ledger = tmp_path / "capabilities.json"
    vcm.capabilities.register("adversarial-review", {"status": "generated"}, ledger)
    monkeypatch.setattr(vcm, "_brain", lambda _db, _s, _n: {"edges": [], "errors": []})
    got = vcm.chain_row("adversarial-review", now=NOW, path=ledger, db=tmp_path / "x.db")
    weekly = vcm.report(now=NOW, path=ledger, env=None, inputs={"edges": [], "errors": []})
    assert got == next(r for r in weekly["rows"] if r["capability"] == "adversarial-review")
    assert (got["acted_on"], got["outcome"]) == (0, 0)
    assert vcm.chain_row("not-a-row", now=NOW, path=ledger, db=tmp_path / "x.db") is None


# ---- partitioned-review's own situation: trial PRC-1 (2026-12-12) ------------------------------


def test_partitioned_review_reads_prc1_and_names_its_first_missing_step():
    base = {"qualifying_seen": 0, "counted": 0, "discordant": 0, "uplift": 0, "fabricated": 0}
    got = lh._partitioned_review_situation(lambda: base)
    assert got["stops_at"] == "no_corpus_yet"
    assert got["counts"] == {
        "qualifying corpora": 0,
        "counted": 0,
        "discordant items": 0,
        "review-only defects": 0,
        "fabricated citations": 0,
    }
    seen = lh._partitioned_review_situation(lambda: {**base, "qualifying_seen": 2})
    assert seen["stops_at"] == "none_counted"
    counted = lh._partitioned_review_situation(
        lambda: {**base, "qualifying_seen": 2, "counted": 1, "uplift": 1}
    )
    assert counted["stops_at"] == "" and counted["counts"]["review-only defects"] == 1

    def boom():
        raise OSError("unreadable")

    assert lh._partitioned_review_situation(boom)["stops_at"] == "unmeasured"
