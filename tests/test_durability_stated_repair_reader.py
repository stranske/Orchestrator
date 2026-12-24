"""Two offload readers must confirm a stated repair before `broke_later` trains the router."""

from __future__ import annotations

import pytest
from test_durability_fix_search_coverage import (
    DAY,
    NOW,
    FixSearch,
    PrView,
    _fix,
    _merged,
    _pr as _gh_pr,
    _sweep,
)

import durability_sweep
import feedback
import stated_repair_reader

ORCH = "stranske/Orchestrator"
TEXT_1297 = (
    "This documentation-only repair finishes the missing acceptance evidence for merged #1297."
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
    monkeypatch.setattr(durability_sweep, "_run_json", lambda args, **_kw: [])
    return tmp_path


def _fake_readers(*relations: str):
    agents = stated_repair_reader.READER_AGENTS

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
    durability, failure_class, _notes = _row("run-1297")
    assert durability == feedback.DURABILITY_UNJUDGEABLE
    assert failure_class == feedback.BROKE_LATER_NOT_REPAIRED
    assert failure_class in feedback.LEARNING_EXCLUDED_FAILURE_CLASSES
    assert not feedback._has_outcome_evidence(
        feedback.DURABILITY_UNJUDGEABLE, "PASS", None, failure_class=failure_class
    )
    assert res["stated_repair"]["rejected"] == 1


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
    assert _row("run-3251")[0] == "broke_later"
    assert res["stated_repair"]["confirmed"] == 1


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


def _merged_pr(number: int, merged_at: int, *, title: str = "merged work") -> dict:
    base = _gh_pr(number, merged_at)
    base["title"] = title
    return base
