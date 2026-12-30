import json
import shlex
from contextlib import closing, redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import adapters
import comparative
import dispatcher
import feedback
import ledger_reconcile
import roles
import storage_lifecycle


@pytest.fixture
def brain(tmp_path, monkeypatch):
    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setattr(adapters, "HANDOFF", tmp_path)
    monkeypatch.setattr(adapters, "LEDGER", tmp_path / "capacity-ledger.ndjson")
    return db


def _reconcile_fixture(tmp_path, **fields):
    log = tmp_path / "example__repo_1.cursor.log"
    result = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "Updated the worker.\nChecks passed.",
        "session_id": "cursor-session-1",
        **fields,
    }
    log.write_text("CLI diagnostic\n" + json.dumps(result) + "\n")
    feedback.record_run("lane-run", "example/repo#1", "implement", "cursor")
    feedback.record_cost("lane-run", cost_usd=0.01, source="langsmith")
    adapters.record_ledger(
        "cursor", run_id="lane-run", log_file=str(log), event="start", cursor_json_output=True
    )
    # The detached dispatcher appends the completion command's stdout to the same log.
    with log.open("a") as stream, redirect_stdout(stream):
        args = [
            "complete",
            "--run-id",
            "lane-run",
            "--agent",
            "cursor",
            "--log-file",
            str(log),
            "--exit-code",
            "0",
            "--cursor-json-output",
        ]
        assert ledger_reconcile.main(args) == 0
    assert log.read_text().endswith("Updated the worker.\nChecks passed.\n")
    assert ledger_reconcile.reconcile(adapters.LEDGER)["written_cost_rows"] == 1
    feedback.record_cost("lane-run", cost_usd=0.02, source="langsmith")
    assert ledger_reconcile.reconcile(adapters.LEDGER)["written_cost_rows"] == 0
    with closing(feedback._conn()) as conn:
        return conn.execute(
            "SELECT tokens_in,tokens_out,cost_usd,source FROM costs WHERE run_id='lane-run'"
        ).fetchone()


@pytest.mark.parametrize(
    "usage",
    [
        pytest.param({"input_tokens": 1000, "output_tokens": 200}, id="snake-case"),
        pytest.param({"inputTokens": 1000, "outputTokens": 200}, id="camel-case"),
        pytest.param({"prompt_tokens": 1000, "completion_tokens": 200}, id="prompt-completion"),
    ],
)
@pytest.mark.parametrize("model", ["Composer 2.5", "composer-2.5", "Composer Pro 2.5"])
def test_cursor_json_result_with_usage_records_a_priced_cost(tmp_path, brain, usage, model):
    lane_argv = adapters.build_command("cursor", "Implement it.", transport="local")
    assert "-p" in lane_argv  # Cursor's alias for --print.
    assert lane_argv[lane_argv.index("--output-format") + 1] == "json"
    offload_argv = adapters.build_command("cursor", "Review it.", transport="offload")
    assert offload_argv[offload_argv.index("--output-format") + 1] == "stream-json"

    tokens_in, tokens_out, cost_usd, source = _reconcile_fixture(tmp_path, model=model, usage=usage)
    assert source == "cursor-cli-json"
    assert (tokens_in, tokens_out) == (1000, 200)
    assert cost_usd == pytest.approx(0.001)


def test_cursor_zero_usage_records_a_measured_zero_cost(tmp_path, brain):
    assert _reconcile_fixture(
        tmp_path, model="Composer 2.5", usage={"input_tokens": 0, "output_tokens": 0}
    ) == (0, 0, 0.0, "cursor-cli-json")


def test_cursor_json_result_without_usage_records_measured_absence(tmp_path, brain):
    assert _reconcile_fixture(tmp_path) == (
        None,
        None,
        None,
        "unmeasured: cursor CLI result has no usage",
    )


@pytest.mark.parametrize(
    ("model", "tokens_in", "expected"),
    [
        ("unknown-model", 7, (7, 3, None, adapters.CURSOR_CLI_UNKNOWN_PRICE)),
        ("Composer 2.5", True, (None, None, None, adapters.CURSOR_CLI_NO_USAGE)),
        ("Composer 2.5", -1, (None, None, None, adapters.CURSOR_CLI_NO_USAGE)),
        ("Composer 2.5", 2**63, (None, None, None, adapters.CURSOR_CLI_NO_USAGE)),
    ],
)
def test_cursor_usage_without_a_price(model, tokens_in, expected):
    result = {"model": model, "usage": {"input_tokens": tokens_in, "output_tokens": 3}}
    assert adapters.cursor_result_cost(result) == expected


@pytest.mark.parametrize("completion", ["ledger", "marker"])
def test_protected_cursor_cost_recovers_late_latency(tmp_path, brain, completion):
    run_id = "lane-run"
    log = tmp_path / "example__repo_1.cursor.log"
    log.write_text(
        json.dumps(
            {
                "type": "result",
                "result": "Completed",
                "model": "Composer 2.5",
                "usage": {"input_tokens": 1000, "output_tokens": 200},
            }
        )
        + "\n"
    )
    feedback.record_run(run_id, "example/repo#1", "implement", "cursor")
    adapters.record_ledger(
        "cursor",
        run_id=run_id,
        log_file=str(log),
        event="start",
        cursor_json_output=True,
        ts=100,
    )

    def cost_row():
        with closing(feedback._conn()) as conn:
            return conn.execute(
                "SELECT tokens_in,tokens_out,cost_usd,latency_s,source FROM costs WHERE run_id=?",
                (run_id,),
            ).fetchone()

    assert ledger_reconcile.reconcile(adapters.LEDGER)["written_cost_rows"] == 1
    assert cost_row() == (1000, 200, 0.001, 0.0, adapters.CURSOR_CLI_COST_SOURCE)
    if completion == "ledger":
        adapters.record_ledger("cursor", run_id=run_id, event="complete", exit=0, ts=160)
    else:
        done = tmp_path / "done"
        done.mkdir()
        (done / f"{run_id}.json").write_text(
            json.dumps({"run_id": run_id, "rc": 0, "rc_of": "agent", "ts": 160})
        )
    assert ledger_reconcile.reconcile(adapters.LEDGER, dry_run=True)["written_cost_rows"] == 0
    assert cost_row() == (1000, 200, 0.001, 0.0, adapters.CURSOR_CLI_COST_SOURCE)
    summary = ledger_reconcile.reconcile(adapters.LEDGER)
    assert summary["marker_backfills"] == int(completion == "marker")
    assert cost_row() == (1000, 200, 0.001, 60.0, adapters.CURSOR_CLI_COST_SOURCE)
    feedback.record_cost(
        run_id,
        tokens_in=1000,
        tokens_out=200,
        cost_usd=0.001,
        source=adapters.CURSOR_CLI_COST_SOURCE,
    )
    assert cost_row() == (1000, 200, 0.001, 60.0, adapters.CURSOR_CLI_COST_SOURCE)
    assert ledger_reconcile.reconcile(adapters.LEDGER)["written_cost_rows"] == 0


def test_protected_cursor_cost_harvests_late_owner_question(tmp_path, brain):
    run_id = "lane-run"
    target = "example/repo#1"
    log = tmp_path / "example__repo_1.cursor.log"
    question = {"question": "Enable the export?", "default": "Leave it disabled"}
    log.write_text(
        json.dumps(
            {
                "type": "result",
                "result": "Completed\nOWNER_QUESTION: " + json.dumps(question),
                "model": "Composer 2.5",
                "usage": {"input_tokens": 1000, "output_tokens": 200},
            }
        )
        + "\n"
    )
    feedback.record_run(run_id, target, "implement", "cursor")
    adapters.record_ledger(
        "cursor",
        run_id=run_id,
        target=target,
        log_file=str(log),
        event="start",
        cursor_json_output=True,
    )
    first = ledger_reconcile.reconcile(adapters.LEDGER)
    assert first["log_costs_harvested"] == 1
    assert first["owner_questions_recorded"] == 0

    with log.open("a") as stream, redirect_stdout(stream):
        ledger_reconcile.record_completion(
            run_id=run_id, agent="cursor", log_file=str(log), exit_code=0, cursor_json_output=True
        )

    dry_run = ledger_reconcile.reconcile(adapters.LEDGER, dry_run=True)
    assert dry_run["owner_questions_recorded"] == 0
    assert feedback.open_owner_questions() == []
    assert ledger_reconcile.reconcile(adapters.LEDGER)["owner_questions_recorded"] == 1
    assert ledger_reconcile.reconcile(adapters.LEDGER)["owner_questions_recorded"] == 0
    (recorded,) = feedback.open_owner_questions()
    assert (recorded["question"], recorded["default_action"], recorded["target"]) == (
        question["question"],
        question["default"],
        target,
    )


@pytest.mark.parametrize("output_format", ["json", "stream-json"])
def test_cursor_dispatch_completion_flag_matches_transport(
    tmp_path, brain, monkeypatch, output_format
):
    popen = Mock(return_value=SimpleNamespace(pid=123))
    monkeypatch.setattr(dispatcher.subprocess, "Popen", popen)
    monkeypatch.setattr(dispatcher, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(dispatcher.claims, "update_metadata", Mock(return_value=True))
    monkeypatch.setattr(dispatcher.provision, "worktree_path", Mock(return_value=tmp_path))
    monkeypatch.setattr(storage_lifecycle, "owned_agent_tmpdir", Mock(return_value=None))
    monkeypatch.setattr(
        dispatcher.repo_knowledge, "append_context", lambda prompt, *a, **kw: prompt
    )
    monkeypatch.setattr(
        roles, "activate_dispatch_roles", lambda _a, prompt, **kw: {"prompt": prompt}
    )
    monkeypatch.setattr(dispatcher, "_agent_runtime_prelude", Mock(return_value=""))
    monkeypatch.setattr(dispatcher, "_auth_prelude", Mock(return_value=""))
    monkeypatch.setenv("ORCH_MODEL_PROBE", "0")

    assignment = {
        "agent": "cursor",
        "target": "example/repo#1",
        "task_type": "implement",
        "prompt": "Task",
    }
    plan = dispatcher.plan_dispatch(assignment, dry_run=True)
    if output_format == "stream-json":
        offload_argv = adapters.build_command("cursor", "Task", cwd=tmp_path, transport="offload")
        plan["wrapped"] = plan["wrapped"].replace(
            shlex.join(plan["argv"]), shlex.join(offload_argv)
        )
        plan["argv"] = offload_argv
    argv = plan["argv"]
    assert "-p" in argv
    assert argv[argv.index("--output-format") + 1] == output_format
    assert dispatcher._spawn(plan) == 123

    start = json.loads(adapters.LEDGER.read_text())
    assert start["event"] == "start"
    assert start.get("cursor_json_output") is (True if output_format == "json" else None)
    shell = popen.call_args.args[0][-1]
    # The agent command is one quoted argument of the supervisor, so unquote the wrapper first.
    assert any(shlex.join(argv) in part for part in shlex.split(shell))
    assert ("--cursor-json-output" in shell) == (output_format == "json")


def test_cost_only_cursor_shares_demand_with_a_capacity_constrained_agent():
    result = comparative.shadow_prices(
        {"codex": {"implement": 0.9}, "cursor": {"implement": 0.7}},
        {"implement": 5},
        {"codex": {"implement": 0.2}, "cursor": {"implement": 0.1}},
        {"codex": 0.4},
        {"codex": 0.0, "cursor": 1.0},
        cost_only_agents=frozenset({"cursor"}),
    )
    assert result["status"] == "optimal"
    assert result["assignment"]["implement"] == pytest.approx({"codex": 2, "cursor": 3})
    assert result["lambda"] == pytest.approx({"codex": 1.5, "cursor": 0})
    assert result["mu"] == pytest.approx({"implement": 0.6})
    assert result["objective"] == pytest.approx(3.6)


def test_cursor_enters_the_solve_only_with_enough_priced_runs(brain):
    now = 1_800_000_000
    q = {"cursor": {"implement": 0.9}}
    window_start = now - comparative.WINDOW_DAYS * 86400

    def add_run(run_id, source, cost_usd, ts=now):
        feedback.record_run(run_id, "example/repo#1", "implement", "cursor", ts=ts)
        feedback.record_cost(run_id, source=source, cost_usd=cost_usd)

    add_run("missing", "unmeasured: cursor CLI result has no usage", None)
    missing = comparative.measure(brain, {}, now=now, q=q)
    assert missing["excluded"] == ["cursor"]
    assert "unmeasured: cursor CLI result has no usage" in missing["reasons"][0]

    add_run("legacy", "ledger", 0.01)
    add_run("outside-window", "cursor-cli-json", 0.20, ts=window_start - 1)
    for index in range(comparative.MIN_OBS - 1):
        add_run(f"priced-{index}", "cursor-cli-json", 0.05)
    snapshot = {
        "generated_at": now,
        "pools": {
            "cursor-subscription": {
                "agent": "cursor",
                "pacing": {
                    "state": "ok",
                    "used_fraction": 0.5,
                    "effective_reserve": 0.15,
                    "period_end": now + 86400,
                    "burn_per_day": 1.0,
                },
            },
        },
    }
    below = comparative.measure(brain, snapshot, now=now, q=q)
    assert below["excluded"] == ["cursor"]
    assert "excluded: no pacing source (capacity model metered)" in below["reasons"][0]
    assert below["inputs"]["cost"]["cursor"]["implement"] is None

    add_run("threshold", "cursor-cli-json", 0.15, ts=window_start)
    included = comparative.measure(brain, snapshot, now=now, q=q)
    assert included["status"] == "optimal"
    assert included["excluded"] == []
    assert included["lambda"]["cursor"] == 0.0
    assert included["inputs"]["budget"]["cursor"] is None
    expected = 0.05 + 0.10 / comparative.MIN_OBS
    assert included["inputs"]["cost"]["cursor"]["implement"] == pytest.approx(expected)
    assert included["assignment"]["implement"]["cursor"] == comparative.MIN_OBS + 2
    assert included["objective"] == pytest.approx((0.9 - expected) * (comparative.MIN_OBS + 2))


# Measured on the lane log of Ready#704 (2026-11-27, CLI 2026.11.22): usage present, no `model`.
READY_704_USAGE = {
    "inputTokens": 153242,
    "outputTokens": 5039,
    "cacheReadTokens": 1221952,
    "cacheWriteTokens": 0,
}
READY_704_COST = (153242 * 0.50 + 1221952 * 0.20 + 5039 * 2.50) / 1_000_000


def test_a_result_without_a_model_is_priced_from_the_requested_model_with_cache():
    result = {"type": "result", "result": "done", "usage": READY_704_USAGE}
    assert adapters.cursor_result_cost(result, "cursor:composer-2.5") == (
        153242,
        5039,
        pytest.approx(READY_704_COST),
        adapters.CURSOR_CLI_COST_SOURCE,
    )
    write = dict(READY_704_USAGE, cacheReadTokens=0, cacheWriteTokens=1000)
    _, _, cost, _ = adapters.cursor_result_cost({"usage": write}, "Composer 2.5")
    assert cost == pytest.approx((153242 * 0.50 + 1000 * 0.50 + 5039 * 2.50) / 1_000_000)
    # No model anywhere is still unpriced, never guessed.
    assert adapters.cursor_result_cost(result)[2:] == (None, adapters.CURSOR_CLI_UNKNOWN_PRICE)
    bad = dict(READY_704_USAGE, cacheReadTokens=-1)
    assert adapters.cursor_result_cost({"usage": bad}, "composer-2.5")[3] == (
        adapters.CURSOR_CLI_NO_USAGE
    )


def test_reconcile_reprices_a_run_recorded_as_unpriced(tmp_path, brain):
    """The 56 lane runs recorded 'no known price' before the fallback existed get priced on the next
    pass; a run that is still unpriceable keeps its recorded absence and is not rewritten."""
    log = tmp_path / "example__repo_2.cursor.log"
    result = {"type": "result", "subtype": "success", "result": "done", "usage": READY_704_USAGE}
    log.write_text(json.dumps(result) + "\n")
    feedback.record_run("lane-704", "example/repo#2", "implement", "cursor")
    feedback.record_cost(
        "lane-704", tokens_in=153242, tokens_out=5039, source=adapters.CURSOR_CLI_UNKNOWN_PRICE
    )
    adapters.record_ledger(
        "cursor",
        run_id="lane-704",
        log_file=str(log),
        event="start",
        cursor_json_output=True,
        model="cursor:composer-2.5",
    )
    assert ledger_reconcile.reconcile(adapters.LEDGER)["written_cost_rows"] == 1
    with closing(feedback._conn()) as conn:
        row = conn.execute(
            "SELECT tokens_in,tokens_out,cost_usd,source FROM costs WHERE run_id='lane-704'"
        ).fetchone()
    assert row[0:2] == (153242, 5039) and row[3] == adapters.CURSOR_CLI_COST_SOURCE
    assert row[2] == pytest.approx(READY_704_COST, abs=1e-6)
    # Priced now, so protected: a second pass writes nothing.
    assert ledger_reconcile.reconcile(adapters.LEDGER)["written_cost_rows"] == 0


@pytest.mark.parametrize("whole", ["ccusage", "vibe-session", *adapters.CURSOR_CLI_COST_SOURCES])
@pytest.mark.parametrize("trace_first", [False, True])
def test_a_trace_cost_never_replaces_a_whole_run_cost(brain, whole, trace_first):
    records = [("langsmith", 0.1), (whole, 2.0)]
    if not trace_first:
        records.reverse()
    for source, value in records:
        feedback.record_cost("cost-test", cost_usd=value, source=source)
    with closing(feedback._conn()) as conn:
        row = conn.execute("SELECT cost_usd, source FROM costs WHERE run_id='cost-test'").fetchone()
    assert row == (2.0, whole)
