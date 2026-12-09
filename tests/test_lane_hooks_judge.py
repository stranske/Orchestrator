"""closer:judge (owner decision 2026-12-08, "Activate, capped"): partitioned-review at the closer's
judge for a PR whose diff is over the judge's 30,000-character cut, at most 10 parts per PR."""

from __future__ import annotations

import json
import time

import pytest

import capability_advisor
import lane_hooks as lh
import partitioned_review as pr

HOOK = "closer:judge"
CAP = "partitioned-review"


def _section(path: str, lines: int) -> str:
    head = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1,{lines} @@\n"
    return head + "".join(f"+value_{i} = compute({i})  # {path}\n" for i in range(lines))


def _answer() -> dict:
    return {"experiment_id": "advice:t", "capabilities": [{"capability_id": CAP, "bound": True}]}


def _target(side: str) -> str:
    return next(f"o/r#{n}" for n in range(1, 500) if lh.arm(HOOK, CAP, f"o/r#{n}") == side)


def _decide(diff: str, target: str = "o/r#1", runners: dict | None = None, recorded=None):
    return lh.at_decision(
        HOOK,
        target=target,
        repository="o/r",
        text="t",
        context={"judge_diff": diff, "judge_diff_cut": lh.JUDGE_DIFF_CUT, "title": "T"},
        advise=lambda *a, **k: _answer(),
        recorder=(lambda cid, exp, **kw: recorded.append(kw)) if recorded is not None else None,
        record=recorded is not None,
        state={},
        runners=runners if runners is not None else {},
    )


@pytest.fixture(autouse=True)
def _no_ledger_writes(monkeypatch):
    monkeypatch.delenv("ORCH_PARTITIONED_REVIEW_DISABLED", raising=False)
    monkeypatch.setattr(pr, "_capability_heartbeat", lambda *a, **k: None)


BIG = _section("src/app.py", 1200)  # ~50k characters, over the cut


def test_the_judge_hook_binds_partitioned_review_with_a_preparer_a_runner_and_a_caller():
    assert lh.CLOSER_JUDGE_HOOK == HOOK
    assert lh.bound_hooks()[HOOK] == [CAP]
    assert lh.PREPARERS[CAP] is lh.judge_partition_applies
    assert lh.ARM_RUNNERS[CAP] is lh.judge_partition_review
    assert CAP in lh.LANE_FIT
    assert capability_advisor.CONSULT_SITES[HOOK]["caller"].endswith("closer_core.py")
    # Scored by the closer's own disposition, the same reader as closer:repair.
    assert HOOK not in lh.HOOK_OUTCOME_READERS and lh.OUTCOME_READERS["closer"] is lh.closer_outcome
    rows = {
        r["capability"]: r for r in lh.coverage(ledger={}, hooks=lh.bound_hooks(), own={})["rows"]
    }
    assert rows[CAP]["stops_at"] == "no_arm_yet" and rows[CAP]["hooks"] == [HOOK]


def test_coverage_counts_judge_arms_as_hooked():
    def event(target, side):
        meta = {"lane_hook": HOOK, "arm": side, "target": target}
        return {"timestamp": 1, "metadata": meta}

    ledger = {CAP: {"event_history": [event("o/r#1", "invoke"), event("o/r#2", "hold")]}}
    rows = {
        r["capability"]: r for r in lh.coverage(ledger=ledger, hooks={HOOK: [CAP]}, own={})["rows"]
    }
    assert (rows[CAP]["stops_at"], rows[CAP]["invoke"], rows[CAP]["hold"]) == ("", 1, 1)


def test_the_preparer_applies_only_over_the_cut_and_never_when_disabled(monkeypatch):
    cut = lh.JUDGE_DIFF_CUT
    assert lh.judge_partition_applies({"judge_diff": "x" * cut}) is None
    assert lh.judge_partition_applies({}) is None
    assert "cut at 30,000" in lh.judge_partition_applies({"judge_diff": "x" * (cut + 1)})
    monkeypatch.setenv("ORCH_PARTITIONED_REVIEW_DISABLED", "1")
    assert lh.judge_partition_applies({"judge_diff": "x" * (cut + 1)}) is None


def test_an_arm_is_drawn_only_above_the_cut(monkeypatch):
    recorded: list = []
    small = _decide("x" * lh.JUDGE_DIFF_CUT, recorded=recorded)
    assert small["not_applicable"] == [CAP] and not small["invoke"] + small["hold"]
    assert recorded == []  # no arm, no record
    big = _decide(BIG, recorded=recorded)
    assert big["invoke"] + big["hold"] == [CAP] and len(recorded) == 1
    monkeypatch.setenv("ORCH_PARTITIONED_REVIEW_DISABLED", "1")
    off = _decide(BIG, target="o/r#3", recorded=recorded)
    assert off["not_applicable"] == [CAP] and len(recorded) == 1  # kill switch: no arm drawn


def test_the_invoke_arm_runs_the_reading_and_hands_its_text_to_the_judge():
    calls = []

    def runner(ctx):
        calls.append(ctx)
        return {"status": "complete", "text": "NOTES", "partitions": 3}

    got = _decide(BIG, target=_target("invoke"), runners={CAP: runner})
    assert got["append"] == "NOTES" and got["ran"] == {CAP: {"status": "complete", "partitions": 3}}
    assert len(calls[0]["judge_diff"]) == len(BIG) and calls[0]["target"] == _target("invoke")


def test_the_hold_arm_never_runs_the_reading():
    calls = []
    got = _decide(BIG, target=_target("hold"), runners={CAP: lambda ctx: calls.append(ctx)})
    assert got["hold"] == [CAP] and got["append"] == "" and calls == []


@pytest.mark.parametrize(
    "runner",
    [
        lambda ctx: {"status": "failed", "error": "1 of 3 parts failed", "text": None},
        lambda ctx: 1 / 0,
    ],
)
def test_a_failed_reading_adds_nothing_and_is_recorded(runner):
    got = _decide(BIG, target=_target("invoke"), runners={CAP: runner})
    assert got["invoke"] == [CAP]  # intention to treat: the arm stays as drawn
    assert got["append"] == "" and got["run_failed"] == [CAP]
    assert got["ran"][CAP]["status"] == "failed" and got["ran"][CAP]["error"]


# ---- partitioned_review.review_diff: the reading itself ----


def _good(agent, prompt, **kw):
    pid = prompt.split('"partition_id": "', 1)[1].split('"', 1)[0]
    finding = {"path": "src/app.py", "kind": "criterion_met", "criterion": "x", "detail": "adds x"}
    return {"exit": 0, "output": json.dumps({"partition_id": pid, "findings": [finding]})}


def _review(diff: str, offload, select=lambda: {"agent": "gemini"}, **kw):
    return pr.review_diff(
        diff,
        target="o/r#1",
        title="T",
        criteria="- [ ] x",
        offload_fn=offload,
        select_fn=select,
        **kw,
    )


def test_a_complete_reading_returns_notes_for_every_part_with_a_bounded_wall():
    seen = []

    def offload(agent, prompt, **kw):
        seen.append((agent, kw))
        return _good(agent, prompt, **kw)

    started = time.monotonic()
    out = _review(BIG, offload)
    assert out["status"] == "complete" and out["partitions"] == len(seen) >= 2
    assert out["capped"] is False and out["findings"] == len(seen)
    assert "partitioned-review" in out["text"] and "stops at 30,000" in out["text"]
    for agent, kw in seen:
        assert agent == "gemini" and kw["mode"] == "cheap" and kw["max_network_retries"] == 0
        assert kw["timeout"] == pr.DIFF_PARTITION_TIMEOUT and kw["task_type"] == "review"
        assert kw["request_deadline_mono"] - started <= pr.DIFF_WALL_SECONDS + 1


def test_the_reading_is_capped_at_ten_parts_product_code_first():
    diff = (
        _section("package-lock.json", 3000)
        + _section("tests/test_app.py", 3000)
        + "".join(_section(f"src/m{i}.py", 600) for i in range(12))
    )
    seen = []

    def offload(agent, prompt, **kw):
        seen.append(prompt)
        return _good(agent, prompt, **kw)

    out = _review(diff, offload)
    assert out["status"] == "complete"
    assert len(seen) == out["partitions"] == pr.DIFF_MAX_PARTITIONS < out["total_partitions"]
    assert out["capped"] is True and out["dropped_files"] >= 2
    planned = pr.plan_diff_review(diff, target="o/r#1")
    assert {"package-lock.json", "tests/test_app.py"} <= set(planned["dropped_paths"])
    assert "src/m0.py" in seen[0] and "NOT read in full" in out["text"]
    assert all("package-lock.json" not in p for p in seen)


def test_one_failed_part_fails_the_whole_reading_and_returns_no_text():
    def offload(agent, prompt, **kw):
        if "part 2 of" in prompt:
            return {"exit": 124, "output": "", "error": "timed out"}
        return _good(agent, prompt, **kw)

    out = _review(BIG, offload)
    assert out["status"] == "failed" and out["text"] is None and "parts failed" in out["error"]


def test_an_answer_outside_the_shape_fails_the_reading():
    out = _review(BIG, lambda agent, prompt, **kw: {"exit": 0, "output": "looks fine to me"})
    assert out["status"] == "failed" and out["text"] is None


def test_no_reviewer_or_the_kill_switch_means_no_offload(monkeypatch):
    calls = []
    out = _review(BIG, lambda *a, **k: calls.append(a), select=lambda: None)
    assert out["status"] == "failed" and "capacity" in out["error"] and calls == []
    monkeypatch.setenv("ORCH_PARTITIONED_REVIEW_DISABLED", "1")
    assert _review(BIG, lambda *a, **k: calls.append(a))["status"] == "disabled" and calls == []


def test_every_planned_part_fits_the_prompt_limit():
    planned = pr.plan_diff_review(BIG + _section("src/b.py", 900), target="o/r#1", criteria="x")
    for n, part in enumerate(planned["kept"], 1):
        prompt = pr.build_diff_review_prompt(planned["plan"], part, index=n, total=9, cut=30_000)
        assert len(prompt) <= pr.DEFAULT_MAX_PROMPT_CHARS
