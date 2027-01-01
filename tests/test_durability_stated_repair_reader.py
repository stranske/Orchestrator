"""Two offload readers must confirm a stated repair before `broke_later` trains the router."""

from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest
from test_durability_fix_search_coverage import (
    DAY,
    NOW,
    RETRY,
    FixSearch,
    PrView,
    _fix,
    _merged,
    _sweep,
)
from test_durability_fix_search_coverage import _pr as _gh_pr

import durability_sweep
import feedback
import paths
import stated_repair_reader

ORCH = "stranske/Orchestrator"
TEXT_1297 = (
    "This documentation-only repair finishes the missing acceptance evidence for merged #1297."
)
TEXT_1298 = (
    "This documentation-only repair finishes the missing acceptance evidence for merged #1298."
)
REGRESSION_3251 = "A regression I introduced in #3251"


def _row(run_id: str):
    with feedback._conn() as c:
        return c.execute(
            "SELECT durability, failure_class, notes FROM outcomes WHERE run_id=?",
            (run_id,),
        ).fetchone()


@pytest.fixture
def brain(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.delenv(stated_repair_reader.JUDGMENTS_PATH_ENV)
    monkeypatch.setenv("ORCH_RELEARN_HALF_LIFE_DAYS", "0")
    monkeypatch.setattr(durability_sweep, "_run_json", lambda args, **_kw: [])
    return tmp_path


def _fake_readers(*relations: str):
    agents = stated_repair_reader.READER_AGENTS[: stated_repair_reader.READERS_NEEDED]

    def resolve(*_args, **_kwargs):
        answers = {agent: relations[i] for i, agent in enumerate(agents)}
        if len(relations) < len(agents):
            answers[agents[1]] = relations[0]
        status = stated_repair_reader._combine(answers)
        return {
            "status": status,
            "answers": answers,
            "note": stated_repair_reader.readers_note(answers),
        }

    return resolve


def _pending_readers(*_args, **_kwargs):
    return {"status": "pending", "answers": {}, "pair_key": "pending"}


def test_documentation_only_repair_is_not_broke_later(brain, monkeypatch):
    monkeypatch.setattr(
        stated_repair_reader,
        "resolve",
        _fake_readers(
            stated_repair_reader.RELATION_LEFT_OUT,
            stated_repair_reader.RELATION_LEFT_OUT,
        ),
    )
    merged_at = NOW - 40 * DAY
    _merged("run-1297", ORCH, 1297, merged_at)
    view = PrView({(ORCH, 1297): _merged_pr(1297, merged_at, title="earlier change")})
    fix = _fix(1301, merged_at + DAY, TEXT_1297)
    res = _sweep(view, FixSearch({ORCH: [fix]}))
    durability, failure_class, notes = _row("run-1297")
    assert durability == feedback.DURABILITY_UNJUDGEABLE
    assert failure_class == feedback.BROKE_LATER_NOT_REPAIRED
    assert stated_repair_reader.READERS_NOTE in notes
    assert (
        f"{stated_repair_reader.READER_AGENTS[0]}:{stated_repair_reader.RELATION_LEFT_OUT}" in notes
    )
    assert failure_class in feedback.LEARNING_EXCLUDED_FAILURE_CLASSES
    assert not feedback._has_outcome_evidence(
        feedback.DURABILITY_UNJUDGEABLE, "PASS", None, failure_class=failure_class
    )
    assert res["stated_repair"]["rejected"] == 1
    version = feedback.relearn_quality({"implement": {"codex": 0.5}}, window_days=90)
    with feedback._conn() as conn:
        _posterior, n_obs = conn.execute(
            "SELECT posterior,n_obs FROM route_weights WHERE version=? AND task_type=? AND agent=?",
            (version, "implement", "codex"),
        ).fetchone()
    assert n_obs == 0


def test_only_refer_is_not_broke_later(brain, monkeypatch):
    monkeypatch.setattr(
        stated_repair_reader,
        "resolve",
        _fake_readers(
            stated_repair_reader.RELATION_ONLY_REFER,
            stated_repair_reader.RELATION_ONLY_REFER,
        ),
    )
    merged_at = NOW - 40 * DAY
    _merged("run-refer", ORCH, 1297, merged_at)
    view = PrView({(ORCH, 1297): _merged_pr(1297, merged_at)})
    fix = _fix(1301, merged_at + DAY, TEXT_1297)
    res = _sweep(view, FixSearch({ORCH: [fix]}))
    durability, failure_class, _notes = _row("run-refer")
    assert durability == feedback.DURABILITY_UNJUDGEABLE
    assert failure_class == feedback.BROKE_LATER_NOT_REPAIRED
    assert res["stated_repair"]["rejected"] == 1


def test_split_readers_do_not_confirm_broke_later(brain, monkeypatch):
    monkeypatch.setattr(
        stated_repair_reader,
        "resolve",
        _fake_readers(
            stated_repair_reader.RELATION_FAULT,
            stated_repair_reader.RELATION_LEFT_OUT,
        ),
    )
    merged_at = NOW - 40 * DAY
    _merged("run-split", ORCH, 1297, merged_at)
    view = PrView({(ORCH, 1297): _merged_pr(1297, merged_at)})
    fix = _fix(1301, merged_at + DAY, TEXT_1297)
    res = _sweep(view, FixSearch({ORCH: [fix]}))
    durability, failure_class, _notes = _row("run-split")
    assert durability == feedback.DURABILITY_UNJUDGEABLE
    assert failure_class == feedback.BROKE_LATER_NOT_REPAIRED
    assert res["stated_repair"]["split"] == 1


def test_confirmed_regression_is_broke_later(brain, monkeypatch):
    monkeypatch.setattr(
        stated_repair_reader,
        "resolve",
        _fake_readers(
            stated_repair_reader.RELATION_FAULT,
            stated_repair_reader.RELATION_FAULT,
        ),
    )
    merged_at = NOW - 40 * DAY
    _merged("run-3251", "stranske/Workflows", 3251, merged_at)
    wf = "stranske/Workflows"
    view = PrView({(wf, 3251): _merged_pr(3251, merged_at)})
    fix = _fix(3253, merged_at + 3600, REGRESSION_3251)
    res = _sweep(view, FixSearch({wf: [fix]}))
    durability, failure_class, notes = _row("run-3251")
    assert durability == "broke_later"
    assert failure_class is None
    assert stated_repair_reader.READERS_NOTE in notes
    assert f"{stated_repair_reader.READER_AGENTS[0]}:{stated_repair_reader.RELATION_FAULT}" in notes
    assert f"{stated_repair_reader.READER_AGENTS[1]}:{stated_repair_reader.RELATION_FAULT}" in notes
    assert failure_class not in feedback.LEARNING_EXCLUDED_FAILURE_CLASSES
    assert feedback._has_outcome_evidence("broke_later", "FAIL", None, failure_class=None)
    assert res["stated_repair"]["confirmed"] == 1


def test_one_reader_unavailable_stays_pending(brain, monkeypatch):
    """One answered reader is not enough; partial answers must not train or close the row."""

    def fake_offload(agent: str, _prompt: str) -> dict | None:
        if agent == stated_repair_reader.READER_AGENTS[0]:
            return {"exit": 0, "output": '{"relation": "fault_repaired"}'}
        return None

    monkeypatch.setattr(stated_repair_reader, "_default_offload", fake_offload)
    merged_at = NOW - 40 * DAY
    _merged("run-partial", ORCH, 1297, merged_at)
    view = PrView({(ORCH, 1297): _merged_pr(1297, merged_at)})
    fix = _fix(1301, merged_at + DAY, TEXT_1297)
    res = _sweep(view, FixSearch({ORCH: [fix]}))
    durability, _failure_class, notes = _row("run-partial")
    assert durability == "pending"
    assert stated_repair_reader.READERS_NOTE in notes
    assert res["stated_repair"]["waiting"] == 1
    judgments = stated_repair_reader.load_judgments()
    key = stated_repair_reader.pair_key(ORCH, 1297, 1301)
    assert stated_repair_reader.READER_AGENTS[0] in judgments.get(key, {})


def test_missing_reader_leaves_the_row_pending(brain, monkeypatch):
    monkeypatch.setattr(stated_repair_reader, "resolve", _pending_readers)
    merged_at = NOW - 40 * DAY
    _merged("run-1297", ORCH, 1297, merged_at)
    view = PrView({(ORCH, 1297): _merged_pr(1297, merged_at)})
    fix = _fix(1301, merged_at + DAY, TEXT_1297)
    res = _sweep(view, FixSearch({ORCH: [fix]}))
    assert _row("run-1297")[0] == "pending"
    assert res["stated_repair"]["waiting"] == 1
    assert res["drains"][durability_sweep.DRAIN_REPAIR_READER] == 1
    assert "waiting 1" in durability_sweep.summary_line(res)
    clocks = json.loads((brain / durability_sweep.RETRY_CLOCKS).read_text(encoding="utf-8"))
    assert "run-1297" in clocks


def test_missing_reader_closes_as_broke_later_unchecked_after_horizon(brain, monkeypatch):
    monkeypatch.setattr(stated_repair_reader, "resolve", _pending_readers)
    merged_at = NOW - 40 * DAY
    _merged("run-horizon", ORCH, 1297, merged_at)
    view = PrView({(ORCH, 1297): _merged_pr(1297, merged_at)})
    fix = _fix(1301, merged_at + DAY, TEXT_1297)
    first = _sweep(view, FixSearch({ORCH: [fix]}))
    assert _row("run-horizon")[0] == "pending"
    assert first["drains"][durability_sweep.DRAIN_REPAIR_READER] == 1
    closed = _sweep(view, FixSearch({ORCH: [fix]}), now=NOW + RETRY)
    durability, failure_class, notes = _row("run-horizon")
    assert (durability, failure_class) == (
        feedback.DURABILITY_UNJUDGEABLE,
        feedback.BROKE_LATER_UNCHECKED,
    )
    assert "awaiting stated-repair readers" in notes
    assert closed["retry_closed"] >= 1


def test_classify_stated_repair_routes_through_readers_wiring_pin():
    """Source pin: bypassing readers in classify_durability is the deliberate-break target."""
    text = (paths.MODULE_DIR / "durability_sweep.py").read_text(encoding="utf-8")
    needle = "return _stated_repair_reader_verdict("
    assert (
        text.count(needle) == 1
    ), "classify_durability must return through stated-repair readers exactly once"


def test_stated_repair_sweep_calls_reader_verdict(brain, monkeypatch):
    """Runtime guard for deliberate-break: stated repairs must reach reader verdict, not broke_later."""
    calls: list[int] = []
    real = durability_sweep._stated_repair_reader_verdict

    def track(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(durability_sweep, "_stated_repair_reader_verdict", track)
    monkeypatch.setattr(
        stated_repair_reader,
        "resolve",
        _fake_readers(
            stated_repair_reader.RELATION_LEFT_OUT,
            stated_repair_reader.RELATION_LEFT_OUT,
        ),
    )
    merged_at = NOW - 40 * DAY
    _merged("run-invoke", ORCH, 1297, merged_at)
    view = PrView({(ORCH, 1297): _merged_pr(1297, merged_at)})
    fix = _fix(1301, merged_at + DAY, TEXT_1297)
    _sweep(view, FixSearch({ORCH: [fix]}))
    assert calls == [1]


def test_stated_repair_reader_reuses_cached_pair_judgment():
    calls: list[str] = []

    def fake_offload(agent: str, _prompt: str) -> dict:
        calls.append(agent)
        return {"exit": 0, "output": '{"relation": "left_out"}'}

    judgments: dict = {}
    fix_ctx = {"number": 1301, "title": "fix: docs", "body": TEXT_1297}
    out = stated_repair_reader.resolve(
        ORCH,
        1297,
        "earlier title",
        fix_ctx,
        _offload_fn=fake_offload,
        judgments=judgments,
        now=NOW,
    )
    assert out["status"] == "rejected"
    first_calls = len(calls)
    out2 = stated_repair_reader.resolve(
        ORCH,
        1297,
        "earlier title",
        fix_ctx,
        _offload_fn=fake_offload,
        judgments=judgments,
        now=NOW,
    )
    assert out2["status"] == "rejected"
    assert len(calls) == first_calls


def test_reader_backfill_rejects_documentation_only_broke_later(brain, monkeypatch):
    monkeypatch.setattr(
        stated_repair_reader,
        "resolve",
        _fake_readers(
            stated_repair_reader.RELATION_LEFT_OUT,
            stated_repair_reader.RELATION_LEFT_OUT,
        ),
    )
    merged_at = NOW - 40 * DAY
    run_id = "run-backfill"
    feedback.record_run(run_id, f"{ORCH}#1297", "implement", "codex", mode="remote", ts=merged_at)
    note = (
        "durability_sweep: later fix PR #1301 states it repairs this change; "
        "revert status: no revert"
    )
    feedback.record_outcome(
        run_id,
        adjudicated_verdict="PASS",
        merged=True,
        durability="broke_later",
        notes=note,
    )
    with feedback._conn() as c:
        c.execute(
            "UPDATE outcomes SET durability_checked_ts=? WHERE run_id=?",
            (NOW - 10 * DAY, run_id),
        )
    rows, remaining = durability_sweep._reader_backfill_runs(limit=5)
    assert remaining == 1 and rows[0]["run_id"] == run_id
    merged_pr = _merged_pr(1297, merged_at)
    merged_pr["repo"] = ORCH
    fix = _fix(1301, merged_at + DAY, TEXT_1297)
    cache = {
        ORCH: {
            "since": merged_at,
            "covered_from": merged_at,
            "items": {1301: fix},
            "reads": 1,
            "error": None,
        }
    }
    summary = {
        "reader_backfill": dict.fromkeys(
            (
                "selected",
                "remaining",
                "confirmed",
                "rejected",
                "split",
                "waiting",
                "durable",
                "closed",
                "role_runs",
                "stuck",
            ),
            0,
        ),
        "stated_repair": {"confirmed": 0, "rejected": 0, "split": 0, "waiting": 0},
        "details": [],
        "unjudgeable": 0,
    }
    durability_sweep._recheck_reader_backfill(
        summary,
        rows[0],
        merged_pr,
        grace_days=durability_sweep.GRACE_DAYS,
        revert_cache={},
        fix_cache=cache,
        fix_since={ORCH: merged_at},
        clocks={},
        now=NOW,
        dry_run=False,
    )
    assert summary["reader_backfill"]["rejected"] == 1
    durability, failure_class, _ = _row(run_id)
    assert (durability, failure_class) == (
        feedback.DURABILITY_UNJUDGEABLE,
        feedback.BROKE_LATER_NOT_REPAIRED,
    )


def _merged_pr(number: int, merged_at: int, *, title: str = "merged work") -> dict:
    base = _gh_pr(number, merged_at)
    base["title"] = title
    return base


def _backfill_row(run_id: str, number: int, merged_at: int) -> None:
    feedback.record_run(
        run_id, f"{ORCH}#{number}", "implement", "codex", mode="remote", ts=merged_at
    )
    feedback.record_outcome(
        run_id,
        adjudicated_verdict="PASS",
        merged=True,
        durability="broke_later",
        notes=(
            "durability_sweep: later fix PR #1301 states it repairs this change; "
            "revert status: no revert"
        ),
    )
    with feedback._conn() as c:
        c.execute(
            "UPDATE outcomes SET durability_checked_ts=? WHERE run_id=?",
            (NOW - 10 * DAY, run_id),
        )


def test_long_sentence_excerpt_keeps_the_pr_reference():
    sentence = "word " * 300 + "and this repairs the regression introduced in #1297"
    assert len(sentence) > 1300
    excerpt = stated_repair_reader.mention_excerpt(sentence, 1297, ORCH)
    assert len(excerpt) <= stated_repair_reader.CONTEXT_LIMIT
    assert "#1297" in excerpt


@pytest.mark.parametrize(
    "output",
    [
        "not fault_repaired; cannot determine the relation",
        '{"relation": "fault_repaired" | "left_out" | "only_refer"}',
        "fault_repaired | left_out | only_refer",
        '{"relation": "fault_repaired"} but it could be left_out',
        '{"relation": "fault_repaired"} {"relation": "left_out"}',
        '{"relation": "maybe"}',
        "fault_repaired",
    ],
)
def test_ambiguous_reader_output_is_no_answer(output):
    assert stated_repair_reader._parse_answer(output) is None


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ('{"relation": "left_out"}', stated_repair_reader.RELATION_LEFT_OUT),
        ('Answer:\n{"relation": "fault_repaired"}\n', stated_repair_reader.RELATION_FAULT),
        ('```json\n{"relation": "only_refer"}\n```', stated_repair_reader.RELATION_ONLY_REFER),
    ],
)
def test_json_answer_inside_prose_is_read(output, expected):
    assert stated_repair_reader._parse_answer(output) == expected


def test_corrupt_judgments_are_reported_and_missing_ones_are_not(brain, capsys):
    assert stated_repair_reader.load_judgments() == {}
    assert capsys.readouterr().err == ""
    (brain / stated_repair_reader.JUDGMENTS_FILE).write_text("{not json")
    assert stated_repair_reader.load_judgments() == {}
    err = capsys.readouterr().err
    assert "load judgments failed (JSONDecodeError)" in err


def test_reader_exception_is_reported_without_its_prompt(monkeypatch, capsys):
    import dispatcher

    def boom(*_a, **_k):
        raise RuntimeError("secret prompt text")

    monkeypatch.setattr(dispatcher, "offload", boom)
    assert stated_repair_reader._default_offload("gemini", "secret prompt text") is None
    err = capsys.readouterr().err
    assert "reader gemini failed (RuntimeError)" in err and "secret" not in err


def _one_reader_answers(monkeypatch):
    def fake_offload(agent: str, _prompt: str) -> dict | None:
        if agent == stated_repair_reader.READER_AGENTS[0]:
            return {"exit": 0, "output": '{"relation": "fault_repaired"}'}
        return None

    monkeypatch.setattr(stated_repair_reader, "_default_offload", fake_offload)


def test_pending_reader_note_keeps_the_named_pr(brain, monkeypatch):
    _one_reader_answers(monkeypatch)
    merged_at = NOW - 40 * DAY
    feedback.record_run("run-issue", f"{ORCH}#1200", "implement", "codex", mode="local")
    feedback.record_outcome(
        "run-issue",
        adjudicated_verdict="PASS",
        merged=True,
        durability="pending",
        notes="local delegate PR #1297 merged on the branch this run pushed (fix/1200-x)",
    )
    view = PrView({(ORCH, 1297): _merged_pr(1297, merged_at)})
    fix = _fix(1301, merged_at + DAY, TEXT_1297)
    _sweep(view, FixSearch({ORCH: [fix]}))
    durability, _failure_class, notes = _row("run-issue")
    assert durability == "pending"
    assert stated_repair_reader.READERS_NOTE in notes
    assert f"{durability_sweep.JUDGED_PR_MARKER}1297 (" in notes, notes


def test_horizon_close_keeps_its_unread_since_note(brain, monkeypatch):
    _one_reader_answers(monkeypatch)
    merged_at = NOW - 40 * DAY
    _merged("run-partial-horizon", ORCH, 1297, merged_at)
    view = PrView({(ORCH, 1297): _merged_pr(1297, merged_at)})
    fix = _fix(1301, merged_at + DAY, TEXT_1297)
    _sweep(view, FixSearch({ORCH: [fix]}))
    _sweep(view, FixSearch({ORCH: [fix]}), now=NOW + RETRY)
    durability, failure_class, notes = _row("run-partial-horizon")
    assert (durability, failure_class) == (
        feedback.DURABILITY_UNJUDGEABLE,
        feedback.BROKE_LATER_UNCHECKED,
    )
    assert "unread since" in notes, notes


def test_pending_backfill_row_is_counted_waiting_once(brain, monkeypatch):
    monkeypatch.setattr(stated_repair_reader, "resolve", _pending_readers)
    merged_at = NOW - 40 * DAY
    _backfill_row("run-backfill-wait", 1297, merged_at)
    view = PrView({(ORCH, 1297): _merged_pr(1297, merged_at)})
    fix = _fix(1301, merged_at + DAY, TEXT_1297)
    res = _sweep(view, FixSearch({ORCH: [fix]}))
    assert res["reader_backfill"]["selected"] == 1, res["reader_backfill"]
    assert res["reader_backfill"]["waiting"] == 1, res["reader_backfill"]


def test_reader_backfill_skips_accepted_role_rows(brain):
    merged_at = NOW - 40 * DAY
    _backfill_row("run-acting", 1297, merged_at)
    _backfill_row("run-role", 1297, merged_at)
    feedback.record_influence_edge(
        target_run_id="run-acting",
        influence_type="role",
        influence_id="run-role",
        source_run_id="run-role",
        accepted=True,
    )
    rows, remaining = durability_sweep._reader_backfill_runs(limit=5)
    assert [row["run_id"] for row in rows] == ["run-acting"] and remaining == 1


def test_unit_repair_resolves_a_stated_repair_through_the_readers(brain, monkeypatch):
    import partitioned_review

    ctx = {"number": 1301, "title": "fix: regression", "body": REGRESSION_3251, "sentence": ""}
    monkeypatch.setattr(
        durability_sweep,
        "_fix_followup_status",
        lambda *a, **k: (durability_sweep.STATED_REPAIR, "later fix PR #1301 states it", ctx),
    )
    facts = {
        "repo": ORCH,
        "number": 3251,
        "merged_ts": NOW - 40 * DAY,
        "merge_sha": "abc",
        "closing_issues": [],
    }

    def readers(relation: str):
        return lambda _agent, _prompt: {"exit": 0, "output": json.dumps({"relation": relation})}

    repair, note = partitioned_review._unit_repair(
        facts,
        now=NOW,
        fix_cache={},
        since={},
        _reader_fn=readers(stated_repair_reader.RELATION_FAULT),
    )
    assert repair is True and "confirmed" in note
    truth = partitioned_review.unit_truth(
        window_closed=True,
        repair=repair,
        break_component=False,
        break_verdict=None,
        break_hollow=None,
    )
    assert truth == partitioned_review.TRUTH_REAL
    (brain / stated_repair_reader.JUDGMENTS_FILE).unlink()
    repair, _note = partitioned_review._unit_repair(
        facts,
        now=NOW,
        fix_cache={},
        since={},
        _reader_fn=readers(stated_repair_reader.RELATION_LEFT_OUT),
    )
    assert repair is None


def _offload_answer(relation: str):
    def reader(_agent: str, _prompt: str) -> dict:
        return {"exit": 0, "output": json.dumps({"relation": relation})}

    return reader


def test_dry_run_skips_stated_repair_reader_offloads(brain):
    """Regression: `--dry-run` must not invoke reader offloads (issue #2130)."""
    calls: list[str] = []

    def reader(agent: str, _prompt: str) -> dict:
        calls.append(agent)
        return {"exit": 0, "output": '{"relation": "fault_repaired"}'}

    merged_at = NOW - 40 * DAY
    _merged("run-dry-run", ORCH, 1297, merged_at)
    view = PrView({(ORCH, 1297): _merged_pr(1297, merged_at)})
    fix = _fix(1301, merged_at + DAY, TEXT_1297)
    _sweep(view, FixSearch({ORCH: [fix]}), dry_run=True, _reader_fn=reader)
    assert calls == []


def test_sweep_saves_reader_judgments_after_each_resolve(brain, monkeypatch):
    saves: list[int] = []
    real_save = stated_repair_reader.save_judgments

    def track_save(data: dict) -> None:
        saves.append(len(data))
        real_save(data)

    monkeypatch.setattr(stated_repair_reader, "save_judgments", track_save)
    merged_at = NOW - 40 * DAY
    _backfill_row("run-save-a", 1297, merged_at)
    _backfill_row("run-save-b", 1298, merged_at + 60)
    view = PrView(
        {
            (ORCH, 1297): _merged_pr(1297, merged_at),
            (ORCH, 1298): _merged_pr(1298, merged_at + 60),
        }
    )
    fix_a = _fix(1301, merged_at + DAY, TEXT_1297)
    fix_b = _fix(1302, merged_at + 2 * DAY, TEXT_1298)
    _sweep(
        view,
        FixSearch({ORCH: [fix_a, fix_b]}),
        _reader_fn=_offload_answer(stated_repair_reader.RELATION_LEFT_OUT),
    )
    assert len(saves) >= 2, saves
    assert (brain / stated_repair_reader.JUDGMENTS_FILE).is_file()


def test_a_long_loop_does_not_use_up_the_readers_time(monkeypatch):
    mono = {"t": 0.0}

    def monotonic() -> float:
        return mono["t"]

    monkeypatch.setattr(durability_sweep.time, "monotonic", monotonic)
    budget = durability_sweep._ReaderOffloadBudget(max_offloads=10, wall_seconds=600)
    mono["t"] = 9999.0
    questions: list[str] = []

    def reader(agent: str, _prompt: str) -> dict:
        questions.append(agent)
        return {"exit": 0, "output": '{"relation": "left_out"}'}

    gated = durability_sweep._gated_reader_fn(reader, budget)
    assert gated("gemini", "prompt") is not None
    assert questions == ["gemini"]


def test_the_limit_still_ends_the_readings(monkeypatch):
    mono = {"t": 0.0}

    def monotonic() -> float:
        return mono["t"]

    monkeypatch.setattr(durability_sweep.time, "monotonic", monotonic)
    budget = durability_sweep._ReaderOffloadBudget(max_offloads=100, wall_seconds=10)

    def reader(_agent: str, _prompt: str) -> dict:
        mono["t"] += 5.0
        return {"exit": 0, "output": '{"relation": "left_out"}'}

    gated = durability_sweep._gated_reader_fn(reader, budget)
    assert gated("gemini", "one") is not None
    assert gated("cursor", "two") is not None
    assert gated("gemini", "three") is None
    assert budget.exhausted


def test_reader_offload_budget_defers_remaining_backfill(brain, monkeypatch):
    monkeypatch.setattr(durability_sweep, "READER_OFFLOADS_PER_RUN", 2)
    merged_at = NOW - 40 * DAY
    _backfill_row("run-budget-a", 1297, merged_at)
    _backfill_row("run-budget-b", 1298, merged_at + 60)
    view = PrView(
        {
            (ORCH, 1297): _merged_pr(1297, merged_at),
            (ORCH, 1298): _merged_pr(1298, merged_at + 60),
        }
    )
    fix_a = _fix(1301, merged_at + DAY, TEXT_1297)
    fix_b = _fix(1302, merged_at + 2 * DAY, TEXT_1298)
    res = _sweep(
        view,
        FixSearch({ORCH: [fix_a, fix_b]}),
        _reader_fn=_offload_answer(stated_repair_reader.RELATION_LEFT_OUT),
    )
    backfill = res["reader_backfill"]
    assert backfill["offloads_used"] == 2, backfill
    assert backfill["deferred"] == 1, backfill
    assert backfill["rejected"] == 1, backfill


def test_the_default_question_reaches_an_agent(monkeypatch):
    """The real `dispatcher.offload` entry must let the readers' call through.

    Every other test here replaces the call, which is how a retired transport went unseen: it
    refuses before any process starts. The first step behind that refusal is stubbed, so nothing
    is launched, and the call must arrive there.
    """
    import dispatcher

    arrived = []

    def launch(agent, prompt, **kwargs):
        arrived.append((agent, prompt, kwargs["cwd"], kwargs["mode"]))
        return {"exit": 0, "output": '{"relation": "left_out"}'}

    # The guard in front of `offload`, rebuilt around a stub with the real signature.
    launch.__signature__ = inspect.signature(dispatcher.offload)
    monkeypatch.setattr(dispatcher, "offload", dispatcher._offload_entry(launch))
    for agent in stated_repair_reader.READER_AGENTS:
        result = stated_repair_reader._default_offload(agent, "the question")
        assert stated_repair_reader.answer_or_reason(result) == ("left_out", ""), result
    assert [row[0] for row in arrived] == list(stated_repair_reader.READER_AGENTS)
    assert all(row[1] == "the question" and row[3] == "assess" for row in arrived)
    # An empty folder of its own, never the program's working tree.
    assert all(row[2] != "." and not Path(row[2]).exists() for row in arrived)


def test_the_sweep_line_counts_answers_and_names_why_the_rest_failed(brain):
    merged_at = NOW - 40 * DAY
    _backfill_row("run-refused", 1297, merged_at)
    refusal = "old Closer controlled data-only transport is retired"
    res = _sweep(
        PrView({(ORCH, 1297): _merged_pr(1297, merged_at)}),
        FixSearch({ORCH: [_fix(1301, merged_at + DAY, TEXT_1297)]}),
        _reader_fn=lambda _agent, _prompt: {"exit": 2, "output": "", "error": refusal},
    )
    line = durability_sweep.summary_line(res)
    asked = len(stated_repair_reader.READER_AGENTS)  # each refusal moves on to the next reader
    assert f"offloads used {asked}, answered 0; unanswered 1x codex: {refusal}" in line, line


def _hold(monkeypatch, *agents: str):
    import dispatcher

    monkeypatch.setattr(
        dispatcher, "shed_hold", lambda agent: f"{agent} is held" if agent in agents else None
    )


def _resolve(reader, judgments: dict) -> dict:
    fix_ctx = {"number": 1301, "title": "fix: docs", "body": TEXT_1297}
    return stated_repair_reader.resolve(
        ORCH, 1297, "earlier", fix_ctx, _offload_fn=reader, judgments=judgments, now=NOW
    )


@pytest.mark.parametrize("held", [("codex",), ("gemini", "cursor"), ("codex", "gemini")])
def test_a_reader_on_hold_is_replaced_and_never_asked(monkeypatch, held):
    """On 2026-12-31 all 40 questions of a sweep went to a held Gemini, and nothing was read."""
    _hold(monkeypatch, *held)
    asked: list[str] = []

    def reader(agent: str, _prompt: str) -> dict:
        asked.append(agent)
        return {"exit": 0, "output": '{"relation": "left_out"}'}

    assert _resolve(reader, {})["status"] == "rejected"
    assert len(asked) == 2 and not set(asked) & set(held), asked


def test_a_reader_that_fails_is_replaced(monkeypatch):
    first = stated_repair_reader.READER_AGENTS[0]

    def reader(agent: str, _prompt: str) -> dict | None:
        return None if agent == first else {"exit": 0, "output": '{"relation": "left_out"}'}

    out = _resolve(reader, {})
    assert out["status"] == "rejected" and first not in out["answers"], out


def test_an_answer_from_another_readers_family_does_not_count(monkeypatch):
    """Gemini's tool can fall back to a Claude model; Claude twice is one family, not two."""
    import dispatcher

    models = {
        "claude": "claude-sonnet-5-6",
        "gemini": "claude-sonnet-5-5-high",
        "cursor": "composer",
    }

    def offload(agent: str, _prompt: str, **_kwargs) -> dict:
        if agent == "codex":
            return {"exit": 1, "error": "down"}
        return {"exit": 0, "model": models[agent], "output": '{"relation": "fault_repaired"}'}

    monkeypatch.setattr(dispatcher, "offload", offload)
    assert set(_resolve(None, {})["answers"]) == {"claude", "cursor"}


def test_answers_stored_by_the_earlier_readers_still_count():
    stored = {"gemini": "fault_repaired", "cursor": "fault_repaired", "status": "confirmed"}
    key = stated_repair_reader.pair_key(ORCH, 1297, 1301)
    asked: list[str] = []
    out = _resolve(lambda agent, _prompt: asked.append(agent), {key: stored})
    assert out["status"] == "confirmed" and asked == []


@pytest.mark.parametrize("free", [0, 1])
def test_a_sweep_with_too_few_free_readers_asks_nobody_and_says_so(brain, monkeypatch, free):
    """One free reader cannot give a verdict, and a question would start the row's 7-day clock."""
    _hold(monkeypatch, *stated_repair_reader.READER_AGENTS[free:])
    merged_at = NOW - 40 * DAY
    _backfill_row("run-held", 1297, merged_at)
    asked: list[str] = []
    for now in (NOW, NOW + RETRY + DAY):
        res = _sweep(
            PrView({(ORCH, 1297): _merged_pr(1297, merged_at)}),
            FixSearch({ORCH: [_fix(1301, merged_at + DAY, TEXT_1297)]}),
            _reader_fn=lambda agent, _prompt: asked.append(agent),
            now=now,
        )
        line = durability_sweep.summary_line(res)
        assert asked == [] and _row("run-held")[0] == "broke_later"
        assert "offloads used 0, answered 0; on a quota hold" in line, line
        assert "deferred 0 (reader offload budget) and 1 (too few readers free)" in line, line


def test_the_sweep_line_counts_two_answers(brain):
    merged_at = NOW - 40 * DAY
    _backfill_row("run-answered", 1297, merged_at)
    res = _sweep(
        PrView({(ORCH, 1297): _merged_pr(1297, merged_at)}),
        FixSearch({ORCH: [_fix(1301, merged_at + DAY, TEXT_1297)]}),
        _reader_fn=_offload_answer(stated_repair_reader.RELATION_LEFT_OUT),
    )
    assert "offloads used 2, answered 2, deferred 0" in durability_sweep.summary_line(res)


def test_a_test_without_a_state_folder_cannot_touch_the_live_answers():
    # No `brain` here on purpose: this is the situation of a test that forgets it.
    live = stated_repair_reader._state_dir() / stated_repair_reader.JUDGMENTS_FILE
    assert stated_repair_reader._judgments_path() != live
