"""The adjudicator on NEW disputes, live, in shadow: certified once, graded on truth (#643)."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager

import pytest

import adjudicator_live as live
import feedback
import paths
import roles
import switch_review


@pytest.fixture(autouse=True)
def _durability_truth_label(monkeypatch):
    """These tests pin the durability label's grading; the acceptance-primary label (default
    since 2026-12-10) is pinned in tests/test_adjudicator_acceptance_truth.py."""
    monkeypatch.setenv("ORCH_ADJUDICATOR_TRUTH", "durability")


@pytest.fixture
def world(tmp_path, monkeypatch):
    sha = live._toy_repository(tmp_path)
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    # The advice event's daily lineage heartbeat must never reach the live capability ledger.
    monkeypatch.setattr(feedback, "_capability_daily_heartbeat", lambda *_a, **_k: None)
    now = int(time.time())
    with feedback._conn() as conn:
        conn.execute(
            "INSERT INTO runs(run_id,ts,target) VALUES ('live-1',?,'owner/repo#1')", (now,)
        )
        conn.execute(
            "INSERT INTO outcomes(run_id,verifier_verdict,adjudicated_verdict,merged) "
            "VALUES ('live-1','NON_PASS','PASS',1)"
        )
    calls = []

    def runner(**kw):
        calls.append(kw)
        return {
            "backend_run_id": "backend-live",
            "backend": "stub",
            "proposal": {"decision": "uphold_blocker", "rationale": "x"},
            "advisory_plan": {"decision": "uphold_blocker"},
            "errors": [],
        }

    @contextmanager
    def provider(target, head):
        assert (target, head) == ("owner/repo#1", sha)
        yield str(tmp_path / "repo")

    snapshot = {"number": 1, "headRefOid": sha, "body": live.AC_BODY}
    monkeypatch.setattr(
        live.retro,
        "_gh_json",
        lambda _args: {"total_count": 0, "check_runs": []},
    )
    common = dict(
        db=feedback.DB_PATH,
        path=tmp_path / "live.json",
        now=now + 1,
        env={},
        evidence_reader=lambda _row: live._evidence_for(sha),
        runner=runner,
        provider=provider,
        snapshot_reader=lambda _t: snapshot,
    )
    return {
        "sha": sha,
        "now": now,
        "calls": calls,
        "common": common,
        "path": tmp_path / "live.json",
    }


def test_a_new_dispute_is_certified_and_advised_once_without_touching_outcomes(world):
    first = live.run_live(**world["common"])
    assert (first["attempted"], first["advised"], first["uncertified"]) == (1, 1, 0)
    row = first["rows"][0]
    assert row["certification"]["status"] == "certified" and row["source"] == "live"
    assert row["decision"] == "uphold_blocker" and row["disposition"] == "uphold_blocker"
    call = world["calls"][0]
    assert call["source"] == "live" and isinstance(call["case"], roles.CollectedAdjudicationCase)
    second = live.run_live(**world["common"])
    assert second["attempted"] == 0 and len(world["calls"]) == 1
    with sqlite3.connect(feedback.DB_PATH) as conn:
        assert conn.execute(
            "SELECT verifier_verdict,adjudicated_verdict FROM outcomes"
        ).fetchall() == [("NON_PASS", "PASS")]
    report = json.loads(world["path"].read_text())
    assert report["summary"]["cases"] == 1 and report["population"] == 1


def test_later_truth_grades_the_live_advice(world):
    live.run_live(**world["common"])
    checked = feedback.DURABILITY_DETECTION_SINCE + 10
    with feedback._conn() as conn:
        conn.execute(
            "UPDATE outcomes SET durability='broke_later', durability_checked_ts=? WHERE run_id='live-1'",
            (checked,),
        )
    graded = live.run_live(**world["common"])
    # uphold_blocker against a delivery that broke later is agreement.
    assert graded["summary"]["graded"] == 1 and graded["summary"]["agree"] == 1
    line = live.weekly_line(world["path"])
    assert line.startswith(
        "live: disputes 1, advised 1, uncertified 0, graded 1 (agree 1, disagree 0)"
    )
    assert (
        "; agreement 1.000; balanced accuracy UNKNOWN against 0.75; qualification insufficient_sample;"
        in line
    )


@pytest.mark.parametrize("already_retired", [False, True])
def test_retired_legacy_cohort_backfills_advice_receipts_without_dispatch(world, already_retired):
    from copy import deepcopy

    first = live.run_live(**world["common"])
    template = first["rows"][0]
    rows = []
    with feedback._conn() as conn:
        conn.execute("DELETE FROM completion_events")
        for number in range(20):
            run_id = f"legacy-{number}"
            target = f"owner/repo#{number + 10}"
            conn.execute(
                "INSERT INTO runs(run_id,ts,target) VALUES (?,?,?)", (run_id, world["now"], target)
            )
            conn.execute(
                "INSERT INTO outcomes(run_id,verifier_verdict,adjudicated_verdict,merged,"
                "durability,durability_checked_ts) VALUES (?,'NON_PASS','PASS',1,?,?)",
                (
                    run_id,
                    "broke_later" if number < 10 else "durable",
                    feedback.DURABILITY_DETECTION_SINCE + 10,
                ),
            )
            row = deepcopy(template)
            row.update(
                run_id=run_id,
                target=target,
                case_id=live.retro._case_id(
                    {
                        "run_id": run_id,
                        "verifier_verdict": "NON_PASS",
                        "adjudicated_verdict": "PASS",
                    }
                ),
            )
            row.pop("advice_event", None)
            rows.append(row)
    report = json.loads(world["path"].read_text())
    report.update(rows=rows, retirement={"role": "role-adjudicator"} if already_retired else None)
    world["path"].write_text(json.dumps(report))
    with sqlite3.connect(feedback.DB_PATH) as conn:
        before = conn.execute("SELECT * FROM outcomes ORDER BY run_id").fetchall()

    def receipts():
        with sqlite3.connect(feedback.DB_PATH) as conn:
            return conn.execute(
                "SELECT event_id,payload_json FROM completion_events WHERE producer=? AND phase=? "
                "ORDER BY event_id",
                (live.retro.LIVE_ADVICE_PRODUCER, live.retro.LIVE_ADVICE_PHASE),
            ).fetchall()

    result = live.run_live(**world["common"])
    assert result["retired"] and result["attempted"] == 0
    assert (result["summary"]["graded"], result["summary"]["agree"]) == (20, 10)
    recorded = receipts()
    assert len(recorded) == 20
    assert {json.loads(payload)["live_shadow"]["target"] for _, payload in recorded} == {
        row["target"] for row in rows
    }
    again = live.run_live(**world["common"])
    assert again["retired"] and receipts() == recorded
    recovered = live.reconcile_live(
        db=feedback.DB_PATH, path=world["path"].with_name("recovered.json")
    )
    assert recovered == result["summary"], "the full retired sample survives report loss"
    line = live.weekly_line(world["path"])
    assert "graded 20 (agree 10, disagree 10)" in line
    # Every FAIL upheld, every PASS upheld too: balanced accuracy 0.5 retires on judgment.
    assert "agreement 0.500; balanced accuracy 0.500 against 0.75; qualification retired" in line
    assert len(world["calls"]) == 1, "retirement must prevent any new role dispatch"
    with sqlite3.connect(feedback.DB_PATH) as conn:
        assert conn.execute("SELECT * FROM outcomes ORDER BY run_id").fetchall() == before


def test_a_body_without_criteria_is_uncertified_and_never_dispatched(world):
    common = {
        **world["common"],
        "snapshot_reader": lambda _t: {
            "number": 1,
            "headRefOid": world["sha"],
            "body": "no criteria",
        },
    }
    result = live.run_live(**common)
    assert (result["attempted"], result["advised"], result["uncertified"]) == (1, 0, 1)
    summary = json.loads(world["path"].read_text())["summary"]
    assert summary["uncertified_reasons"] == {"no_criteria": 1}
    assert "uncertified reasons: no_criteria 1" in live.weekly_line(world["path"])
    assert live.uncertified_class("qualified prompt exceeds byte limit; x") == "prompt_too_large"
    assert live.uncertified_class("something new") == "other"
    assert world["calls"] == []
    assert "explicit acceptance criteria" in result["rows"][0]["certification"]["reason"]


def test_certified_case_carries_check_runs_for_evaluated_sha(world):
    row = {
        "target": "owner/repo#1",
        "packet": live.retro.build_packet(
            {"target": "owner/repo#1"}, live._evidence_for(world["sha"])
        ),
    }
    row["packet"]["ground_truth_evidence"]["head_sha"] = "b" * 40
    detail_url = "https://api.github.com/repos/owner/repo/check-runs/2"

    def github_reader(args):
        endpoint = args[1]
        if "commits/" in endpoint:
            assert endpoint == (
                f"repos/owner/repo/commits/{world['sha']}/check-runs"
                "?filter=all&per_page=100&page=1"
            )
            return {
                "total_count": 2,
                "check_runs": [
                    {
                        "id": 1,
                        "head_sha": world["sha"],
                        "name": "unit",
                        "conclusion": "success",
                        "url": "https://api.github.com/repos/owner/repo/check-runs/1",
                    },
                    {
                        "id": 2,
                        "head_sha": world["sha"],
                        "name": "lint",
                        "conclusion": "failure",
                        "url": detail_url,
                    },
                ],
            }
        assert endpoint == detail_url
        return {
            "head_sha": world["sha"],
            "details_url": "https://github.com/owner/repo/actions/runs/9/job/2",
        }

    case = live.certify(
        row,
        world["path"].parent / "repo",
        {"number": 1, "headRefOid": "b" * 40, "body": live.AC_BODY},
        github_reader=github_reader,
        runtime_events_reader=lambda: [
            {
                "event_id": "runtime-ac-1",
                "target": "owner/repo#1",
                "observed_head_sha": world["sha"],
                "audit_evidence": [
                    {
                        "command": "python3 -m pytest tests/test_proof.py::test_proof",
                        "status": "PASS",
                        "returncode": 0,
                    }
                ],
            }
        ],
        log_reader=lambda endpoint: (
            "first line\nlast failing line"
            if endpoint.endswith("/actions/jobs/2/logs")
            else pytest.fail(f"unexpected log endpoint: {endpoint}")
        ),
    )
    execution = live.roles._collected_snapshot(case)["ground_truth_evidence"][
        "live_execution_evidence"
    ]
    assert execution["evaluated_sha"] == world["sha"]
    assert [(run["name"], run["conclusion"], run["sha"]) for run in execution["check_runs"]] == [
        ("unit", "success", world["sha"]),
        ("lint", "failure", world["sha"]),
    ]
    assert execution["check_runs"][1]["api_url"] == detail_url
    assert execution["check_runs"][1]["log_tail"].endswith("last failing line")
    assert execution["check_runs"][1]["log_provenance"] == {
        "api_url": "https://api.github.com/repos/owner/repo/actions/jobs/2/logs",
        "sha": world["sha"],
    }
    assert execution["runtime_ac_command_results"] == [
        {
            "command": "tests/test_proof.py::test_proof",
            "status": "PASS",
            "returncode": 0,
            "event_id": "runtime-ac-1",
            "producer": "runtime_ac_gate",
            "target": "owner/repo#1",
            "sha": world["sha"],
        }
    ]
    # A response for another revision must never be relabeled with the evaluated SHA.
    for corrupt_detail in (False, True):
        for returned_sha in (None, "b" * 40):

            def mismatched_reader(args):
                response = github_reader(args)
                if corrupt_detail and args[1] == detail_url:
                    response["head_sha"] = returned_sha
                elif not corrupt_detail and "commits/" in args[1]:
                    response["check_runs"][0]["head_sha"] = returned_sha
                return response

            with pytest.raises(ValueError, match="revision differs from evaluated commit"):
                live.certify(
                    row,
                    world["path"].parent / "repo",
                    {"number": 1, "headRefOid": "b" * 40, "body": live.AC_BODY},
                    github_reader=mismatched_reader,
                    runtime_events_reader=lambda: [],
                    log_reader=lambda _url: pytest.fail("must reject before reading a log"),
                )


def test_named_test_command_requires_exact_pytest_target():
    assert live._same_named_test_command(
        "tests/test_proof.py::test_proof", "python3 -m pytest tests/test_proof.py::test_proof"
    )
    assert not live._same_named_test_command(
        "tests/test_proof.py::test_proof", "echo 'pytest tests/test_proof.py::test_proof'"
    )
    assert not live._same_named_test_command(
        "tests/test_proof.py::test_proof",
        "python3 -m pytest --collect-only tests/test_proof.py::test_proof",
    )


def test_check_runs_keep_pending_conclusions_and_mark_non_actions_logs_unavailable():
    def github_reader(args):
        if "commits/" in args[1]:
            return {
                "total_count": 2,
                "check_runs": [
                    {"id": 1, "head_sha": "a" * 40, "name": "pending", "conclusion": None},
                    {"id": 2, "head_sha": "a" * 40, "name": "external", "conclusion": "failure"},
                ],
            }
        return {"head_sha": "a" * 40, "details_url": "https://example.invalid/external-check"}

    runs = live._check_run_evidence(
        "owner/repo#1", "a" * 40, github_reader, lambda _endpoint: pytest.fail("no log fetch")
    )
    assert runs[0]["conclusion"] is None
    assert runs[1]["log_unavailable"] == "Actions job URL unavailable"


def test_execution_evidence_paginates_and_bounds_failure_logs(monkeypatch):
    monkeypatch.setattr(live, "CHECK_RUN_PAGE_SIZE", 1)
    calls = []

    def reader(args):
        endpoint = args[1]
        calls.append(endpoint)
        if "/commits/" in endpoint:
            page = int(endpoint.rsplit("=", 1)[1])
            return {
                "total_count": 2,
                "check_runs": [
                    {
                        "id": page,
                        "head_sha": "a" * 40,
                        "name": f"job-{page}",
                        "conclusion": "failure",
                    }
                ],
            }
        job = endpoint.rsplit("/", 1)[1]
        return {
            "head_sha": "a" * 40,
            "details_url": f"https://github.com/owner/repo/actions/runs/9/job/{job}",
        }

    result = live._execution_evidence(
        {"target": "owner/repo#1"},
        "a" * 40,
        ["Run `python3 -m pytest tests/test_proof.py`"],
        github_reader=reader,
        runtime_events_reader=lambda: [],
        log_reader=lambda _endpoint: "early\n" + "x" * 8_000 + "\nlast failure",
    )
    assert [row["name"] for row in result["check_runs"]] == ["job-1", "job-2"]
    assert any("per_page=1&page=2" in endpoint for endpoint in calls)
    assert all(row["log_tail"].endswith("last failure") for row in result["check_runs"])
    assert all(len(row["log_tail"].encode()) < 4_200 for row in result["check_runs"])
    assert result["runtime_ac_command_results"] == []
    assert result["unknowns"] == ["python3 -m pytest tests/test_proof.py"]


def test_named_command_results_reject_other_heads_and_commands():
    command = "python3 -m pytest tests/test_proof.py"
    event = {
        "event_id": "right",
        "target": "owner/repo#1",
        "observed_head_sha": "a" * 40,
        "audit_evidence": [{"command": command, "status": "PASS", "returncode": 0}],
    }
    wrong_head = {**event, "event_id": "other-head", "observed_head_sha": "b" * 40}
    wrong_target = {**event, "event_id": "other-target", "target": "owner/other#1"}
    wrong_command = {
        **event,
        "event_id": "other-command",
        "audit_evidence": [{"command": "echo " + command, "status": "PASS"}],
    }
    result = live._command_result(
        command, [wrong_head, wrong_target, wrong_command, event], "owner/repo#1", "a" * 40
    )
    assert result["event_id"] == "right"


def test_exact_head_runtime_events_are_not_hidden_by_newer_unrelated_events(world):
    payload = {
        "runtime_ac_gate": {
            "target": "owner/repo#1",
            "observed_head_sha": world["sha"],
            "audit_evidence": [{"command": "pytest test_proof.py", "status": "PASS"}],
        }
    }
    with feedback._conn() as conn:
        conn.execute(
            "INSERT INTO completion_events "
            "(event_id,schema_version,run_id,event_type,phase,producer,payload_json,"
            "content_hash,created_ts,updated_ts) "
            "VALUES ('exact-head',1,'live-1','verification','shadow','runtime_ac_gate',?,'h',1,1)",
            (json.dumps(payload),),
        )
        conn.executemany(
            "INSERT INTO completion_events "
            "(event_id,schema_version,run_id,event_type,phase,producer,payload_json,"
            "content_hash,created_ts,updated_ts) "
            "VALUES (?,1,'live-1','verification','shadow','runtime_ac_gate','{}','h',2,2)",
            [(f"unrelated-{i}",) for i in range(1_001)],
        )
    events = live._runtime_events_for_sha("owner/repo#1", world["sha"])
    assert [event["event_id"] for event in events] == ["exact-head"]
    assert events[0]["producer"] == "runtime_ac_gate"


def test_failure_detail_unavailable_keeps_the_check_conclusion():
    def reader(args):
        if "/commits/" in args[1]:
            return {
                "total_count": 1,
                "check_runs": [
                    {"id": 7, "head_sha": "a" * 40, "name": "unit", "conclusion": "failure"}
                ],
            }
        raise RuntimeError("API temporarily unavailable")

    runs = live._check_run_evidence("owner/repo#1", "a" * 40, reader, lambda _url: "")
    assert runs[0]["conclusion"] == "failure"
    assert runs[0]["log_unavailable"] == "check-run detail unavailable"


def test_a_source_file_between_one_and_three_mib_reaches_the_prompt_limit(tmp_path):
    live._toy_repository(tmp_path)
    repository = tmp_path / "repo"
    source_size = 1_170_000
    (repository / "proof.txt").write_text("x" * source_size, encoding="utf-8")
    live.retro._local_git(repository, "commit", "--amend", "--no-edit", "-a")
    sha = live.retro._local_git(repository, "rev-parse", "HEAD").decode().strip()
    row = {"target": "owner/repo#1"}
    row["packet"] = live.retro.build_packet(row, live._evidence_for(sha))

    case = live.certify(
        row,
        repository,
        {"number": 1, "headRefOid": sha, "body": live.AC_BODY},
        github_reader=lambda _args: {"total_count": 0, "check_runs": []},
        runtime_events_reader=lambda: [],
    )

    collection = live.roles._collected_snapshot(case)["ground_truth_evidence"]["collected_evidence"]
    assert "source_byte_limit_exceeded" not in {gap["kind"] for gap in collection["gaps"]}
    (source,) = collection["sources"]
    assert source["byte_length"] == source_size
    assert source["complete"] and "bytes_utf8" in source


def test_certification_keeps_the_qualified_prompt_size_refusal(world, monkeypatch):
    row = {
        "target": "owner/repo#1",
        "packet": live.retro.build_packet(
            {"target": "owner/repo#1"}, live._evidence_for(world["sha"])
        ),
    }
    monkeypatch.setattr(
        live,
        "_execution_evidence",
        lambda *args, **kwargs: {"oversized": "x" * live.LIVE_PROMPT_BYTE_LIMIT},
    )
    with pytest.raises(ValueError, match="qualified prompt exceeds byte limit"):
        live.certify(
            row,
            world["path"].parent / "repo",
            {"number": 1, "headRefOid": world["sha"], "body": live.AC_BODY},
        )


def test_named_tests_exclude_code_spans_and_include_commands_outside_acceptance(world):
    assert live._named_test_commands(
        ["`src/foo.py` uses `ORCH_X` and `True`; run `python3 -m pytest tests/test_extra.py`."]
    ) == ["python3 -m pytest tests/test_extra.py"]
    assert live._named_test_commands(["```bash\npytest tests/test_extra.py\n```"]) == [
        "pytest tests/test_extra.py"
    ]
    row = {
        "target": "owner/repo#1",
        "packet": live.retro.build_packet(
            {"target": "owner/repo#1"}, live._evidence_for(world["sha"])
        ),
    }
    body = live.AC_BODY + "\n## Validation\nRun `pytest tests/test_extra.py`.\n"
    case = live.certify(
        row,
        world["path"].parent / "repo",
        {"number": 1, "headRefOid": world["sha"], "body": body},
        runtime_events_reader=lambda: [],
    )
    execution = live.roles._collected_snapshot(case)["ground_truth_evidence"][
        "live_execution_evidence"
    ]
    assert execution["unknowns"] == [
        "tests/test_proof.py::test_proof",
        "pytest tests/test_extra.py",
    ]


@pytest.mark.parametrize(
    "response",
    [
        None,
        {},
        {"total_count": True, "check_runs": []},
        {"total_count": "1", "check_runs": []},
        {"total_count": -1, "check_runs": []},
        {"total_count": 1, "check_runs": [None]},
        {"total_count": 1, "check_runs": [{"id": 1, "conclusion": "success"}]},
        {"total_count": 1, "check_runs": [{"name": "unit", "conclusion": "success"}]},
        {"total_count": 1, "check_runs": [{"id": True, "name": "unit", "conclusion": "success"}]},
    ],
)
def test_malformed_check_run_evidence_is_rejected(response):
    if isinstance(response, dict):
        for check in response.get("check_runs", []):
            if isinstance(check, dict):
                check["head_sha"] = "a" * 40
    with pytest.raises(ValueError):
        live._check_run_evidence("owner/repo#1", "a" * 40, lambda _args: response, lambda _url: "")


def test_check_run_pagination_cannot_end_before_total_count():
    pages = iter(
        [
            {
                "total_count": 2,
                "check_runs": [
                    {"id": 1, "head_sha": "a" * 40, "name": "unit", "conclusion": "success"}
                ],
            },
            {"total_count": 2, "check_runs": []},
        ]
    )
    with pytest.raises(ValueError, match="before total_count"):
        live._check_run_evidence(
            "owner/repo#1", "a" * 40, lambda _args: next(pages), lambda _url: ""
        )


def test_log_failure_is_explicit_and_exhausted_budget_skips_detail_calls(monkeypatch):
    calls = []

    def reader(args):
        calls.append(args[1])
        if "/commits/" in args[1]:
            return {
                "total_count": 1,
                "check_runs": [
                    {"id": 7, "head_sha": "a" * 40, "name": "unit", "conclusion": "failure"}
                ],
            }
        return {
            "head_sha": "a" * 40,
            "details_url": "https://github.com/owner/repo/actions/runs/9/job/7",
        }

    def unavailable(_url):
        raise RuntimeError("log unavailable")

    runs = live._check_run_evidence("owner/repo#1", "a" * 40, reader, unavailable)
    assert runs[0]["log_unavailable"] == "Actions job log unavailable"
    assert runs[0]["log_provenance"]["sha"] == "a" * 40
    calls.clear()
    monkeypatch.setattr(live, "EXECUTION_EVIDENCE_BYTES", 0)
    runs = live._check_run_evidence("owner/repo#1", "a" * 40, reader, unavailable)
    assert len(calls) == 1
    assert runs[0]["log_unavailable"] == "execution evidence budget exhausted"


def test_no_named_commands_skip_events_and_malformed_event_reader_is_rejected():
    def never():
        pytest.fail("No runtime-event scan is needed without a named test")

    common = {
        "github_reader": lambda _args: {"total_count": 0, "check_runs": []},
        "runtime_events_reader": never,
    }
    assert (
        live._execution_evidence({"target": "owner/repo#1"}, "a" * 40, ["`True`"], **common)[
            "unknowns"
        ]
        == []
    )
    with pytest.raises(ValueError, match="malformed evidence"):
        live._execution_evidence(
            {"target": "owner/repo#1"},
            "a" * 40,
            ["`pytest test_proof.py`"],
            **{**common, "runtime_events_reader": lambda: None},
        )


def test_certification_refuses_a_packet_without_ground_truth(world):
    with pytest.raises(ValueError, match="ground-truth evidence"):
        live.certify(
            {
                "target": "owner/repo#1",
                "packet": {"disputed_finding": {"decision": {"evaluated_sha": world["sha"]}}},
            },
            world["path"].parent / "repo",
            {"number": 1, "headRefOid": world["sha"], "body": live.AC_BODY},
        )


def test_the_kill_switch_and_the_limit_hold(world):
    off = live.run_live(**{**world["common"], "env": {live.LIVE_SWITCH: "off"}})
    assert off["disabled"] and not world["path"].exists()
    none = live.run_live(**{**world["common"], "limit": 0})
    assert none["attempted"] == 0 and world["calls"] == []
    assert live.configured_limit({live.LIVE_LIMIT: "7"}) == 7
    assert live.configured_limit({live.LIVE_LIMIT: "x"}) == live.DEFAULT_LIMIT


def test_weekly_review_prints_the_live_line(world, monkeypatch, tmp_path):
    live.run_live(**world["common"])
    monkeypatch.setattr(live, "report_path", lambda: world["path"])
    saved_report = world["path"].read_bytes()
    with feedback._conn() as conn:
        conn.execute(
            "UPDATE outcomes SET durability='broke_later', durability_checked_ts=? WHERE run_id='live-1'",
            (feedback.DURABILITY_DETECTION_SINCE + 10,),
        )
    text_path = tmp_path / "switch-review.txt"
    switch_review.write_text_report(
        {
            "review_days": 7,
            "raise_count": 0,
            "held_off": [],
            "on_but_idle": [],
            "unconditioned": [],
            "mirror_drift": {"status": "ok"},
            "adjudicator_shadow": "adjudicator shadow: cases 0",
            "adjudicator_live": live.weekly_line(),
        },
        text_path,
    )
    shadow_lines = [
        line
        for line in text_path.read_text().splitlines()
        if line.startswith("adjudicator shadow:")
    ]
    assert len(shadow_lines) == 1
    assert shadow_lines[0].startswith(
        "adjudicator shadow: cases 0; live: disputes 1, advised 1, uncertified 0, "
        "graded 1 (agree 1, disagree 0)"
    )
    assert (
        "; agreement 1.000; balanced accuracy UNKNOWN against 0.75; qualification insufficient_sample;"
        in shadow_lines[0]
    )
    assert "drainable=dispatch and durability grading" in shadow_lines[0]
    assert world["path"].read_bytes() == saved_report
    assert len(world["calls"]) == 1
    # "Advised" is the Brain's `live_shadow_advice` event, not the report: losing the report does
    # not advise the same dispute again.
    world["path"].write_text(json.dumps({"rows": [], "summary": {}, "population": 1}))
    again = live.run_live(**world["common"])
    assert again["attempted"] == 0 and len(world["calls"]) == 1


@pytest.mark.parametrize("report_state", ["missing", "empty", "retry"])
def test_persisted_advice_survives_report_loss_and_still_grades(world, report_state, tmp_path):
    first = live.run_live(**world["common"])
    original = first["rows"][0]
    report = json.loads(world["path"].read_text())
    if report_state == "missing":
        world["path"].unlink()
    else:
        report["rows"] = []
        if report_state == "retry":
            report["rows"] = [
                {key: original[key] for key in ("case_id", "run_id", "target", "source")}
            ]
            report["rows"][0].update(error="backend interrupted", attempts=1)
        world["path"].write_text(json.dumps(report))
    saved = world["path"].read_bytes() if world["path"].exists() else None
    with feedback._conn() as conn:
        conn.execute(
            "UPDATE outcomes SET durability='broke_later', durability_checked_ts=? "
            "WHERE run_id='live-1'",
            (feedback.DURABILITY_DETECTION_SINCE + 10,),
        )
    with sqlite3.connect(feedback.DB_PATH) as conn:
        before = list(conn.iterdump())

    line = live.weekly_line(world["path"])
    assert "advised 1, uncertified 0, graded 1 (agree 1, disagree 0)" in line
    assert "agreement 1.000; balanced accuracy UNKNOWN against 0.75" in line
    assert (world["path"].read_bytes() if world["path"].exists() else None) == saved

    # Explicit-db reconciliation and the next daily pass recover the same observation.
    recovered_path = tmp_path / "recovered.json"
    summary = live.reconcile_live(db=feedback.DB_PATH, path=recovered_path)
    assert (summary["advised"], summary["graded"], summary["agree"]) == (1, 1, 1)
    second = live.run_live(**world["common"])
    assert second["attempted"] == 0 and len(world["calls"]) == 1
    assert second["summary"] == summary
    recovered = second["rows"]
    assert len(recovered) == 1
    assert recovered[0]["case_id"] == original["case_id"]
    assert recovered[0]["advice_event"] == original["advice_event"]
    assert recovered[0]["certification"]["evaluated_sha"] == world["sha"]
    with sqlite3.connect(feedback.DB_PATH) as conn:
        assert list(conn.iterdump()) == before, "recovery changes no Brain row"


@pytest.mark.parametrize(
    "changes",
    [
        {"validation_status": "rejected"},
        {"producer": "role-verifier"},
        {"phase": "verification"},
        {"run_id": "live-1"},
        {"payload_json": "not json"},
        {"payload_json": "[]"},
        {"payload_json": '{"live_shadow": []}'},
        {"advice": {"case_id": "wrong"}},
        {"advice": {"evaluated_sha": None}},
        {"advice": {"run_id": "missing-run"}},
        {"advice": {"target": "owner/repo#2"}},
        {"advice": {"decision": []}},
    ],
)
def test_receipt_recovery_ignores_rejected_or_invalid_advice(world, changes):
    live.run_live(**world["common"])
    world["path"].unlink()
    with sqlite3.connect(feedback.DB_PATH) as conn:
        if "advice" in changes:
            payload = json.loads(
                conn.execute("SELECT payload_json FROM completion_events").fetchone()[0]
            )
            payload["live_shadow"].update(changes["advice"])
            conn.execute("UPDATE completion_events SET payload_json=?", (json.dumps(payload),))
        else:
            for column, value in changes.items():
                assert column in {
                    "validation_status",
                    "producer",
                    "phase",
                    "run_id",
                    "payload_json",
                }
                conn.execute(f"UPDATE completion_events SET {column}=?", (value,))
        before = list(conn.iterdump())
    assert live._load_rows(world["path"], feedback.DB_PATH) == []
    with sqlite3.connect(feedback.DB_PATH) as conn:
        assert list(conn.iterdump()) == before
    assert not world["path"].exists() and len(world["calls"]) == 1


def test_a_failed_role_run_is_retried_up_to_the_cap_and_counted_as_failed(world):
    boom = {"n": 0}

    def failing_runner(**kw):
        boom["n"] += 1
        raise RuntimeError("backend down")

    common = {**world["common"], "runner": failing_runner}
    first = live.run_live(**common)
    assert (first["attempted"], first["advised"], first["uncertified"]) == (1, 0, 0)
    row = first["rows"][0]
    assert row["certification"]["status"] == "certified" and row["error"] == "backend down"
    assert row["attempts"] == 1 and "proposal" not in row
    assert "; failed 1" in live.weekly_line(world["path"])
    second = live.run_live(**common)
    assert second["attempted"] == 1 and len(second["rows"]) == 1
    assert second["rows"][0]["attempts"] == 2
    assert second["rows"][0]["first_attempted_at"] == row["first_attempted_at"]
    third = live.run_live(**common)
    assert third["rows"][0]["attempts"] == live.MAX_ATTEMPTS
    fourth = live.run_live(**common)
    assert fourth["attempted"] == 0 and boom["n"] == live.MAX_ATTEMPTS, "out of attempts: final"
    summary = json.loads(world["path"].read_text())["summary"]
    assert (summary["failed"], summary["retrying"]) == (1, 0)
    # A backend that answers on the retry gets the case advised (fresh report, one failure first).
    world["path"].unlink()
    live.run_live(**common)
    recovered = live.run_live(**world["common"])
    assert recovered["advised"] == 1 and recovered["rows"][0]["attempts"] == 2


def _environment_runner(calls):
    def runner(**kw):
        calls["n"] += 1
        return {
            "backend": "claude",
            "errors": ["backend exit=1 agent exited 1"],
            "fallback_attempts": [
                {"backend": "gemini", "errors": ["held"], "environment": True},
                {"backend": "claude", "errors": ["weekly limit"], "environment": True},
            ],
        }

    return runner


def test_an_environment_only_failure_does_not_spend_a_case_attempt(world):
    # Attempt 5 (2026-12-10): 12 of 92 certified cases ended undecided, every one because the
    # machine had no backend that could answer; a week-long hold outlasts three daily runs.
    calls = {"n": 0}
    common = {**world["common"], "runner": _environment_runner(calls)}
    for run in range(1, live.MAX_ATTEMPTS + 2):
        report = live.run_live(**common)
        row = report["rows"][0]
        assert report["attempted"] == 1, run
        assert (row["attempts"], row["environment_failures"]) == (run, run)
        assert live.case_attempts(row) == 0 and not live._final(row)
    summary = json.loads(world["path"].read_text())["summary"]
    assert (summary["retrying"], summary["retrying_environment"]) == (1, 1)
    # A backend that answers once the hold clears gets the case advised.
    recovered = live.run_live(**world["common"])
    assert recovered["advised"] == 1 and recovered["rows"][0]["environment_failures"] == 4


def test_environment_failures_are_bounded_on_their_own_counter(world):
    # The bound keeps the drain: a machine that never recovers still ends the case, and the
    # summary names that end separately from a case the role failed.
    calls = {"n": 0}
    common = {**world["common"], "runner": _environment_runner(calls)}
    for _ in range(live.MAX_ENVIRONMENT_FAILURES):
        live.run_live(**common)
    assert calls["n"] == live.MAX_ENVIRONMENT_FAILURES
    assert live.run_live(**common)["attempted"] == 0
    summary = json.loads(world["path"].read_text())["summary"]
    assert (summary["retrying"], summary["final_environment"]) == (0, 1)
    # A failure the answer owns still spends a case attempt.
    answer = {"backend": "claude", "errors": ["x"], "fallback_attempts": [{"environment": False}]}
    assert (
        live.environment_only_failure({"certification": {"status": "certified"}, **answer}) is False
    )
    no_capacity = {"certification": {"status": "certified"}, "errors": [live.NO_CAPACITY_ERROR]}
    assert live.environment_only_failure(no_capacity) is True
    assert live.environment_only_failure({**no_capacity, "error": "backend down"}) is False


def test_a_provisioning_failure_is_an_error_not_a_refusal(world):
    @contextmanager
    def broken_provider(target, head):
        raise OSError("no disk")
        yield  # pragma: no cover

    result = live.run_live(**{**world["common"], "provider": broken_provider})
    row = result["rows"][0]
    assert result["uncertified"] == 0 and row["error"] == "no disk" and "certification" not in row
    assert world["calls"] == [] and not live._final(row)


def test_the_tick_asks_the_module_whether_the_switch_is_on(monkeypatch):
    monkeypatch.delenv(live.LIVE_SWITCH, raising=False)
    assert live.main(["--enabled"]) == 0
    monkeypatch.setenv(live.LIVE_SWITCH, "off")
    assert live.main(["--enabled"]) == 1
    monkeypatch.setenv(live.LIVE_SWITCH, "yes")
    assert live.main(["--enabled"]) == 0
    text = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    needle = 'adjudicator_live.py" --enabled'
    assert text.count(needle) == 1, "the tick reads the live kill switch through the module, once"
    assert "ORCH_ADJUDICATOR_LIVE_SHADOW" not in text, "the shell never reads the switch itself"


def test_saved_proposal_excludes_target_before_cap_while_receipt_writes_fail_then_recovers(
    world, monkeypatch
):
    real_record = feedback.record_completion_event
    real_record_in_conn = feedback._record_completion_event_in_conn
    fail_writes = {"enabled": True}

    def flaky_record_in_conn(conn, run_id, **kwargs):
        if fail_writes["enabled"]:
            raise RuntimeError("brain receipt write failing")
        return real_record_in_conn(conn, run_id, **kwargs)

    def flaky_record(run_id, **kwargs):
        if fail_writes["enabled"]:
            raise RuntimeError("brain receipt write failing")
        return real_record(run_id, **kwargs)

    monkeypatch.setattr(feedback, "_record_completion_event_in_conn", flaky_record_in_conn)
    monkeypatch.setattr(feedback, "record_completion_event", flaky_record)

    @contextmanager
    def multi_provider(target, head):
        assert target in {"owner/repo#1", "owner/repo#2"} and head == world["sha"]
        yield str(world["path"].parent / "repo")

    common = {
        **world["common"],
        "provider": multi_provider,
        "snapshot_reader": lambda target: {
            "number": int(target.split("#")[1]),
            "headRefOid": world["sha"],
            "body": live.AC_BODY,
        },
    }
    first = live.run_live(**common)
    assert (first["attempted"], first["advised"]) == (1, 1)
    assert len(world["calls"]) == 1
    assert "advice_event" not in first["rows"][0]
    assert "brain receipt write failing" in first["rows"][0]["advice_event_error"]
    assert live.retro.live_advised_targets(feedback.DB_PATH) == set()

    # Add a newer dispute for the already-advised target and an older dispute for a second target.
    with feedback._conn() as conn:
        conn.executemany(
            "INSERT INTO runs(run_id,ts,target) VALUES (?,?,?)",
            [
                ("live-1-newer", world["now"] + 3, "owner/repo#1"),
                ("live-2", world["now"] + 2, "owner/repo#2"),
            ],
        )
        conn.executemany(
            "INSERT INTO outcomes(run_id,verifier_verdict,adjudicated_verdict,merged) "
            "VALUES (?,'PASS','NON_PASS',1)",
            [("live-1-newer",), ("live-2",)],
        )

    # Under limit=1 while receipt backfill still fails, owner/repo#1 must be excluded before
    # applying the cap so runner is not invoked for live-1-newer and live-2 gets the slot.
    second = live.run_live(**{**common, "limit": 1, "now": world["now"] + 4})
    assert (second["attempted"], second["advised"]) == (1, 1)
    assert len(world["calls"]) == 2
    assert [row["run_id"] for row in second["rows"]] == ["live-1", "live-2"]

    # Another pass while receipt writes still fail dispatches nothing.
    third = live.run_live(**{**common, "limit": 1, "now": world["now"] + 5})
    assert third["attempted"] == 0 and len(world["calls"]) == 2

    # Recover the writer: backfill persists the original advice without invoking the role again.
    fail_writes["enabled"] = False
    monkeypatch.setattr(feedback, "_record_completion_event_in_conn", real_record_in_conn)
    recovered = live.run_live(**{**common, "limit": 1, "now": world["now"] + 6})
    assert recovered["attempted"] == 0 and len(world["calls"]) == 2
    assert live.retro.live_advised_targets(feedback.DB_PATH) == {
        "owner/repo#1",
        "owner/repo#2",
    }
    with sqlite3.connect(feedback.DB_PATH) as conn:
        payloads = [
            json.loads(raw)["live_shadow"]
            for (raw,) in conn.execute(
                "SELECT payload_json FROM completion_events WHERE producer=? AND phase=? "
                "ORDER BY created_ts,event_id",
                (live.retro.LIVE_ADVICE_PRODUCER, live.retro.LIVE_ADVICE_PHASE),
            ).fetchall()
        ]
    by_target = {item["target"]: item for item in payloads}
    assert by_target["owner/repo#1"]["run_id"] == "live-1"
    assert by_target["owner/repo#1"]["case_id"] == first["rows"][0]["case_id"]
    saved_rows = {row["run_id"]: row for row in json.loads(world["path"].read_text())["rows"]}
    assert "advice_event" in saved_rows["live-1"]
    assert "advice_event_error" not in saved_rows["live-1"]


def test_overlapping_report_writes_use_distinct_staging_files_and_competing_pass_skips_dispatch(
    world, monkeypatch
):
    staged_paths: list = []
    real_replace = live.Path.replace
    nested_done = {"ran": False}

    def spy_replace(self, target):
        if self.parent == world["path"].parent and self.name.endswith(".tmp"):
            staged_paths.append(self)
            if not nested_done["ran"]:
                nested_done["ran"] = True
                live._write_report(
                    world["path"], {"schema": "adjudicator-live/v1", "rows": [{"id": 2}]}
                )
        return real_replace(self, target)

    monkeypatch.setattr(live.Path, "replace", spy_replace)
    live._write_report(world["path"], {"schema": "adjudicator-live/v1", "rows": [{"id": 1}]})
    assert len(staged_paths) == 2 and staged_paths[0] != staged_paths[1]
    assert all(p.parent == world["path"].parent for p in staged_paths)
    assert list(world["path"].parent.glob("*.tmp")) == []
    assert json.loads(world["path"].read_text())["rows"] == [{"id": 1}]
    monkeypatch.setattr(live.Path, "replace", real_replace)
    world["path"].unlink()

    # If an existing writer owns the report, a competing pass must dispatch zero roles and
    # leave work eligible for the next successful pass.
    competing_results: list[dict] = []
    base_runner = world["common"]["runner"]

    def overlapping_runner(**kw):
        competing_results.append(live.run_live(**{**world["common"], "now": world["now"] + 2}))
        return base_runner(**kw)

    first = live.run_live(**{**world["common"], "runner": overlapping_runner})
    assert (first["attempted"], first["advised"]) == (1, 1)
    assert len(world["calls"]) == 1
    assert len(competing_results) == 1
    assert competing_results[0]["attempted"] == 0 and competing_results[0]["advised"] == 0
    assert competing_results[0].get("busy") is True

    # Also verify a competing pass blocked before any work starts leaves work eligible for the next pass.
    with feedback._conn() as conn:
        conn.execute(
            "INSERT INTO runs(run_id,ts,target) VALUES ('live-2',?,'owner/repo#2')",
            (world["now"] + 3,),
        )
        conn.execute(
            "INSERT INTO outcomes(run_id,verifier_verdict,adjudicated_verdict,merged) "
            "VALUES ('live-2','NON_PASS','PASS',1)"
        )

    @contextmanager
    def two_target_provider(target, head):
        assert target in {"owner/repo#1", "owner/repo#2"} and head == world["sha"]
        yield str(world["path"].parent / "repo")

    common_two = {
        **world["common"],
        "provider": two_target_provider,
        "snapshot_reader": lambda target: {
            "number": int(target.split("#")[1]),
            "headRefOid": world["sha"],
            "body": live.AC_BODY,
        },
        "now": world["now"] + 4,
    }
    monkeypatch.setattr(live, "report_path", lambda: world["path"])
    with live._report_writer_lock(world["path"]) as acquired:
        assert acquired is True
        blocked = live.run_live(**common_two)
        assert blocked["attempted"] == 0 and blocked.get("busy") is True
        assert live.main(["--limit", "1"]) == 75
        assert len(world["calls"]) == 1

    orchestrate_text = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    anchor = "if _cadence_due adjudicator-live && _attempt_ok adjudicator-live; then\n"
    cadence_block = anchor + orchestrate_text.split(anchor, 1)[1].split("\nfi\n", 1)[0] + "\nfi\n"
    import subprocess

    for exit_code, expected_marker, expected_stdout in [
        (75, [], "adjudicator live busy"),
        (1, ["fail:adjudicator-live"], ""),
        (0, ["ok:adjudicator-live"], ""),
    ]:
        stamp_dir = world["path"].parent / f"stamp-{exit_code}"
        stamp_dir.mkdir(exist_ok=True)
        events_file = stamp_dir / "events.txt"
        script = (
            "set -euo pipefail\n"
            f'STAMP_DIR="{stamp_dir}"\n'
            'ORCH="/stub"\n'
            "_cadence_due() { return 0; }\n"
            "_attempt_ok() { return 0; }\n"
            "_gh_gate() { return 0; }\n"
            f'_mark_success() {{ echo "ok:$1" >> "{events_file}"; }}\n'
            f'_mark_fail() {{ echo "fail:$1" >> "{events_file}"; }}\n'
            f'python3() {{ if [[ "${{2:-}}" == "--enabled" ]]; then return 0; fi; return {exit_code}; }}\n'
            + cadence_block
        )
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
        recorded_markers = events_file.read_text().splitlines() if events_file.exists() else []
        assert recorded_markers == expected_marker
        if expected_stdout:
            assert expected_stdout in proc.stdout

    after_release = live.run_live(**{**common_two, "now": world["now"] + 5})
    assert (after_release["attempted"], after_release["advised"]) == (1, 1)
    assert len(world["calls"]) == 2
    assert {row["target"] for row in json.loads(world["path"].read_text())["rows"]} == {
        "owner/repo#1",
        "owner/repo#2",
    }


def test_legacy_backfill_keys_on_case_receipt_for_same_target_and_survives_report_loss(
    world, tmp_path
):
    from copy import deepcopy

    first = live.run_live(**world["common"])
    template = first["rows"][0]

    # A Brain without completion_events still passes the table-existence guard in backfill.
    bare_db = tmp_path / "bare.db"
    with sqlite3.connect(bare_db) as conn:
        conn.execute("CREATE TABLE runs(run_id TEXT PRIMARY KEY, ts INTEGER, target TEXT)")
    bare_row = deepcopy(template)
    bare_row.pop("advice_event", None)
    live._backfill_advice_events([bare_row], bare_db)

    rows = []
    with feedback._conn() as conn:
        conn.execute("DELETE FROM completion_events")
        for index, (run_id, durability) in enumerate(
            [("legacy-same-1", "broke_later"), ("legacy-same-2", "durable")]
        ):
            conn.execute(
                "INSERT INTO runs(run_id,ts,target) VALUES (?,?,?)",
                (run_id, world["now"] - 10 + index, "owner/repo#1"),
            )
            conn.execute(
                "INSERT INTO outcomes(run_id,verifier_verdict,adjudicated_verdict,merged,"
                "durability,durability_checked_ts) VALUES (?,'NON_PASS','PASS',1,?,?)",
                (run_id, durability, feedback.DURABILITY_DETECTION_SINCE + 10),
            )
            row = deepcopy(template)
            row.update(
                run_id=run_id,
                target="owner/repo#1",
                case_id=live.retro._case_id(
                    {
                        "run_id": run_id,
                        "verifier_verdict": "NON_PASS",
                        "adjudicated_verdict": "PASS",
                    }
                ),
            )
            row.pop("advice_event", None)
            rows.append(row)

    report = json.loads(world["path"].read_text())
    report["rows"] = rows
    world["path"].write_text(json.dumps(report))

    backfilled = live.run_live(**world["common"])
    assert backfilled["attempted"] == 0 and len(world["calls"]) == 1
    with sqlite3.connect(feedback.DB_PATH) as conn:
        recorded_runs = {
            run_id
            for (run_id,) in conn.execute(
                "SELECT run_id FROM completion_events WHERE producer=? AND phase=? "
                "AND validation_status!='rejected'",
                (live.retro.LIVE_ADVICE_PRODUCER, live.retro.LIVE_ADVICE_PHASE),
            ).fetchall()
        }
    assert recorded_runs == {f"adjudicator-live:{row['case_id']}" for row in rows}

    world["path"].unlink()
    summary = live.reconcile_live(db=feedback.DB_PATH, path=world["path"])
    assert (summary["advised"], summary["graded"], summary["agree"], summary["disagree"]) == (
        2,
        2,
        1,
        1,
    )


@pytest.mark.parametrize(
    "defect",
    [
        "merge-bound verifier finding comment unavailable",
        # 2026-12-07: a GitHub read that failed (58 of 96 replayed disputes, REST budget exhausted).
        "merged PR diff patch unavailable",
        "GitHub check-run total is unavailable",
    ],
)
def test_a_case_refused_by_the_finding_lookup_defect_is_retried_then_certified(world, defect):
    """Orchestrator#1377: 57 cases were refused as "finding comment unavailable" by a lookup defect (fixed
    in adjudicator_retro). Such a refusal is not final, so the fixed lookup reaches them; others stay final.
    A failed GitHub read is the same kind of refusal: the read, not the case.
    """

    def refused(_row):
        raise ValueError(defect)

    first = live.run_live(**{**world["common"], "evidence_reader": refused})
    row = first["rows"][0]
    assert row["certification"] == {"status": "uncertified", "reason": defect}
    assert not live._final(row)
    assert json.loads(world["path"].read_text())["summary"]["refusals_retryable"] == 1
    second = live.run_live(**world["common"])
    assert (second["attempted"], second["advised"]) == (1, 1)
    assert second["rows"][0]["certification"]["status"] == "certified"
    assert second["rows"][0]["attempts"] == 2
    other = {"certification": {"status": "uncertified", "reason": "no criteria"}, "attempts": 1}
    assert live._final(other) is True
    assert live._final({**row, "attempts": live.MAX_ATTEMPTS}) is True


def test_cases_with_known_durability_are_attempted_first(world):
    """Only a case with later truth can be graded now; the daily cap goes to those first."""
    now = world["now"]
    with feedback._conn() as conn:
        conn.execute(
            "INSERT INTO runs(run_id,ts,target) VALUES ('live-2',?,'owner/repo#2')", (now + 5,)
        )
        conn.execute(
            "INSERT INTO outcomes(run_id,verifier_verdict,adjudicated_verdict,merged,durability,"
            "durability_checked_ts) VALUES ('live-2','NON_PASS','PASS',1,NULL,NULL)"
        )
        conn.execute(
            "UPDATE outcomes SET durability='durable', durability_checked_ts=? WHERE run_id='live-1'",
            (feedback.DURABILITY_DETECTION_SINCE + 10,),
        )
    seen = []

    def reader(dispute):
        seen.append(dispute["target"])
        raise ValueError("no criteria")

    live.run_live(**{**world["common"], "evidence_reader": reader, "limit": 1})
    assert seen == ["owner/repo#1"]  # the older, durable case before the newer unknown one
