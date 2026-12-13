"""playbook_miner's re-mine: the drain of the admitted rules' expiry (2026-12-13). No network."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import cadence_registry  # noqa: E402
import playbook_miner as pm  # noqa: E402

DAY = 86400
NOW = 1_797_200_000
LEAD = pm.REMINE_LEAD_DAYS * DAY


def _cand(repo="o/a", sig="autofix:o/a", expires=NOW + 30 * DAY, **kw):
    row = {
        "rule_id": "pbm-" + sig.replace(":", "-").replace("/", "-"),
        "repo": repo,
        "source": "autofix",
        "signature": sig,
        "counted_for_gate0": True,
        "admissible_30d": True,
        "expires_at": expires,
        "prs": 4,
        "candidate_text": f"Format and lint before pushing: rule for {sig} in {repo}.",
    }
    row.update(kw)
    return row


class _Res:
    def __init__(self, payload=None, *, returncode=0):
        self.returncode = returncode
        self.stdout = json.dumps(payload) if payload is not None else ""
        self.stderr = "" if returncode == 0 else "boom"


def _budget_runner(*remaining):
    calls = {"n": 0}

    def runner(args, **kw):
        value = remaining[calls["n"] % len(remaining)]
        calls["n"] += 1
        return _Res(
            {"data": {"rateLimit": {"remaining": value, "resetAt": "2026-12-13T20:00:00Z"}}}
        )

    return runner, calls


@pytest.fixture
def iso(tmp_path, monkeypatch):
    """Isolated candidate file, tombstones, read state and re-mine state."""
    cand = tmp_path / "candidates.json"
    monkeypatch.setattr(pm, "CANDIDATES_PATH", cand)
    monkeypatch.setattr(pm, "ADMIT_FROM", "")
    monkeypatch.setattr(pm, "TOMBSTONES_PATH", tmp_path / "tombstones.json")
    monkeypatch.setattr(pm, "READ_STATE_PATH", tmp_path / "read.json")
    monkeypatch.setattr(pm, "REMINE_STATE_PATH", tmp_path / "remine-state.json")
    monkeypatch.setattr(pm, "OUT_DIR", tmp_path)
    monkeypatch.setattr(pm, "RETRIES", 1)
    monkeypatch.setattr(pm, "fleet_repos", lambda: ["o/a", "o/b"])
    monkeypatch.delenv(pm.MINED_RULES_ENV, raising=False)
    pm._CANDIDATE_CACHE.clear()
    pm.reset_fleet_fetch_state()

    def write(rows, generated_at=NOW - 40 * DAY, errors=None):
        meta = {"repos": 2, "days": 90, **({"errors": errors} if errors else {})}
        cand.write_text(
            json.dumps({"generated_at": generated_at, "meta": meta, "candidates": rows})
        )
        pm._CANDIDATE_CACHE.clear()
        return cand

    return write


# ---- the criterion ---------------------------------------------------------------------------------


def test_not_due_before_the_earliest_admitted_rule_enters_its_lead(iso):
    iso([_cand(expires=NOW + 30 * DAY), _cand(repo="o/b", sig="ci:o/b", expires=NOW + 50 * DAY)])
    status = pm.remine_due(now=NOW)
    assert (status["due"], status["why"]) == (False, "before_lead")
    assert status["due_from"] == NOW + 30 * DAY - LEAD
    line = pm.format_remine(status)
    assert "first lapse " in line and "(2 rules in 2 repos)" in line
    assert "not due; due from " in line and "budget not sampled" in line


def test_due_once_the_earliest_rule_is_within_the_lead_and_no_read_followed(iso):
    iso([_cand(expires=NOW + 10 * DAY)], generated_at=NOW - 50 * DAY)
    status = pm.remine_due(now=NOW)
    assert (status["due"], status["why"]) == (True, "lead")
    assert "re-mine due (lead 14 d from " in pm.format_remine(status)


def test_a_complete_read_inside_the_lead_is_not_repeated_for_a_rule_that_did_not_recur(iso):
    # Without this branch a rule that never recurs re-triggers a full 16-repo read every tick.
    iso([_cand(expires=NOW + 10 * DAY)], generated_at=NOW - 2 * DAY)
    status = pm.remine_due(now=NOW)
    assert (status["due"], status["why"]) == (False, "read_since_lead")
    assert "the lapse stands" in pm.format_remine(status)


def test_a_partial_read_never_counts_as_complete(iso):
    iso([_cand(expires=NOW + 10 * DAY)], generated_at=NOW - 2 * DAY, errors={"o/b": "BudgetStop"})
    assert pm.remine_due(now=NOW)["why"] == "lead"


def test_nothing_admitted_after_every_lapse_is_due_once_then_quiet(iso):
    iso([_cand(expires=NOW - 3 * DAY)], generated_at=NOW - 70 * DAY)
    status = pm.remine_due(now=NOW)
    assert (status["due"], status["why"], status["rules"]) == (True, "lapsed", 0)
    assert "0 rules admitted (last lapse " in pm.format_remine(status)
    pm._write_atomic(pm.REMINE_STATE_PATH, {"last_complete": NOW - DAY})
    quiet = pm.remine_due(now=NOW)
    assert (quiet["due"], quiet["why"]) == (False, "read_since_lapse")
    assert "found nothing to admit" in pm.format_remine(quiet)


def test_an_empty_file_has_nothing_to_drain(iso):
    iso([])
    status = pm.remine_due(now=NOW)
    assert (status["due"], status["why"]) == (False, "nothing_admitted")
    assert "no admitted or lapsed rule to drain" in pm.format_remine(status)


def test_an_unreadable_budget_never_prints_as_a_number(iso):
    iso([_cand()])
    line = pm.format_remine({**pm.remine_due(now=NOW), "budget": None})
    assert "budget unreadable" in line and "headroom" not in line


# ---- the budget ------------------------------------------------------------------------------------


def test_budget_is_the_lowest_of_several_samples():
    runner, calls = _budget_runner(4900, 2600, 4800)
    assert pm.sample_budget(runner, lambda s: None)["remaining"] == 2600
    assert calls["n"] == pm.BUDGET_SAMPLES


def test_budget_with_no_reading_is_none_not_zero(monkeypatch):
    monkeypatch.setattr(pm, "RETRIES", 1)
    assert pm.sample_budget(lambda a, **k: _Res(returncode=1), lambda s: None) is None


# ---- the merge -------------------------------------------------------------------------------------


def test_a_read_with_unread_repos_keeps_exactly_their_previous_rules():
    previous = {
        "generated_at": NOW - 9 * DAY,
        "candidates": [_cand(sig="old-a"), _cand(repo="o/b", sig="old-b")],
    }
    result = {
        "generated_at": NOW,
        "meta": {"repos": 2, "days": 90, "errors": {"o/b": "BudgetStop: floor"}},
        "candidates": [_cand(sig="new-a", expires=NOW + 59 * DAY)],
    }
    merged = pm.merge_with_previous(result, previous)
    assert sorted(c["signature"] for c in merged["candidates"]) == ["new-a", "old-b"]
    assert merged["meta"]["carried_from_previous"] == {"o/b": 1}
    assert merged["meta"]["previous_generated_at"] == NOW - 9 * DAY
    assert merged["gate0"]["errors"] == {"o/b": "BudgetStop: floor"}


def test_a_complete_read_replaces_the_file():
    result = {"generated_at": NOW, "meta": {"repos": 2}, "candidates": [_cand(sig="new-a")]}
    assert pm.merge_with_previous(result, {"candidates": [_cand(repo="o/b", sig="x")]}) is result


def test_run_with_an_unread_repo_never_drops_its_admitted_rules(iso, monkeypatch, tmp_path):
    out = iso([_cand(sig="old-a"), _cand(repo="o/b", sig="old-b")])

    def fetch(repo, since, until, **kw):
        if repo == "o/b":
            raise pm.BudgetStop("GraphQL budget at 2400 (floor 2500)")
        return []

    monkeypatch.setattr(pm, "fetch_repo_prs", fetch)
    result = pm.run(days=90, out=out, cache=tmp_path / "cache", now=NOW)
    written = json.loads(out.read_text())
    assert written == result
    assert [c["signature"] for c in written["candidates"]] == ["old-b"]
    assert written["meta"]["errors"] == {"o/b": "BudgetStop: GraphQL budget at 2400 (floor 2500)"}


def test_a_spent_wall_slice_stops_every_repo_before_any_request(iso, tmp_path):
    iso([])
    calls = {"n": 0}

    def runner(args, **kw):
        calls["n"] += 1
        raise AssertionError("no request after the slice is spent")

    result = pm.run(
        days=5,
        out=tmp_path / "out.json",
        cache=tmp_path / "cache",
        now=NOW,
        runner=runner,
        wall_s=0,
        budget={"remaining": 5000, "resetAt": "x"},
    )
    assert calls["n"] == 0
    assert set(result["meta"]["errors"]) == {"o/a", "o/b"}
    assert all("wall-time slice" in e for e in result["meta"]["errors"].values())


# ---- the driver ------------------------------------------------------------------------------------


def _fake_run(monkeypatch, outcomes):
    """pm.run stand-in: each call pops (errors, new_expiry) and writes the file it would write."""
    seen = []

    def fake(*, days, out, cache, now, light, runner, wall_s, budget, **kw):
        seen.append({"now": now, "light": light, "budget": budget, "days": days})
        errors, expiry = outcomes.pop(0)
        result = {
            "generated_at": now,
            "meta": {"repos": 2, "days": days, **({"errors": errors} if errors else {})},
            "candidates": [_cand(expires=expiry)],
        }
        pm._write_atomic(out, result)
        pm._CANDIDATE_CACHE.clear()
        return result

    monkeypatch.setattr(pm, "run", fake)
    return seen


def test_remine_reads_nothing_when_not_due(iso, monkeypatch):
    iso([_cand(expires=NOW + 30 * DAY)])
    seen = _fake_run(monkeypatch, [])
    runner, calls = _budget_runner(5000)
    status = pm.remine(now=NOW, runner=runner, sleep=lambda s: None)
    assert (status["due"], seen, calls["n"]) == (False, [], 0)


def test_remine_waits_for_the_reset_when_the_lowest_sample_is_near_the_floor(iso, monkeypatch):
    iso([_cand(expires=NOW + 10 * DAY)])
    seen = _fake_run(monkeypatch, [])
    runner, _ = _budget_runner(5000, pm.BUDGET_FLOOR + 100, 5000)
    status = pm.remine(now=NOW, runner=runner, sleep=lambda s: None)
    assert seen == [] and "waiting for the budget reset" in status["action"]
    assert "headroom 100 above the 2500 floor" in pm.format_remine(status)
    assert pm.load_remine_state() == {}


def test_remine_defers_without_reading_when_the_gh_preflight_deferred(iso, monkeypatch):
    iso([_cand(expires=NOW + 10 * DAY)])
    seen = _fake_run(monkeypatch, [])
    status = pm.remine(now=NOW, fetch=False)
    assert seen == [] and "deferred by the gh preflight" in status["action"]


def test_remine_resumes_one_pinned_window_across_ticks_and_moves_the_first_lapse(iso, monkeypatch):
    iso([_cand(expires=NOW + 10 * DAY)])
    seen = _fake_run(
        monkeypatch, [({"o/b": "BudgetStop"}, NOW + 10 * DAY), (None, NOW + 3600 + 59 * DAY)]
    )
    runner, _ = _budget_runner(5000)

    first = pm.remine(now=NOW, runner=runner, sleep=lambda s: None)
    assert "partial, 1 of 2 repos read" in first["action"]
    assert (first["due"], first["why"]) == (True, "in_progress")
    assert pm.load_remine_state()["pinned_now"] == NOW

    second = pm.remine(now=NOW + 3600, runner=runner, sleep=lambda s: None)
    # The cache keys windows by their start, so a resume must reuse the first slice's window end.
    assert [s["now"] for s in seen] == [NOW, NOW]
    assert all(s["light"] and s["days"] == pm.REMINE_DAYS for s in seen)
    assert seen[0]["budget"]["remaining"] == 5000
    assert "complete, 2 repos read" in second["action"]
    assert second["first_expiry"] == NOW + 3600 + 59 * DAY
    state = pm.load_remine_state()
    assert (state["pinned_now"], state["last_complete"]) == (None, NOW)
    assert (second["due"], second["why"]) == (False, "before_lead")
    assert "this run: complete" in pm.format_remine(second)


def test_a_read_that_cannot_finish_closes_after_its_attempt_limit(iso, monkeypatch):
    iso([_cand(expires=NOW + 10 * DAY)])
    monkeypatch.setattr(pm, "REMINE_MAX_ATTEMPTS", 2)
    _fake_run(monkeypatch, [({"o/b": "gone"}, NOW + 10 * DAY), ({"o/b": "gone"}, NOW + 10 * DAY)])
    runner, _ = _budget_runner(5000)
    pm.remine(now=NOW, runner=runner, sleep=lambda s: None)
    closed = pm.remine(now=NOW + 3600, runner=runner, sleep=lambda s: None)
    assert "closed incomplete after 2 attempts; unread o/b" in closed["action"]
    state = pm.load_remine_state()
    assert state["pinned_now"] is None and state["last_closed"]["unread"] == ["o/b"]
    assert (closed["due"], closed["why"]) == (False, "read_since_lead")


# ---- the wiring ------------------------------------------------------------------------------------


def test_the_tick_runs_the_step_hourly_and_names_it_in_the_registry():
    row = cadence_registry.STEP_BY_KEY["playbook-remine"]
    assert row["cadence_days"] == cadence_registry.CADENCE_DAYS_FOR["hourly"]
    shell = (ROOT / "orchestrate.sh").read_text()
    # Fragment pin (CLAUDE.md §1): absent if the step stopped calling the drain; exactly one site.
    needle = '/playbook_miner.py" "${remine' + "_args[@]}"
    assert shell.count(needle) == 1
    assert shell.count("_cadence_due playbook" + "-remine") == 1


def test_cli_status_prints_the_due_condition(iso, monkeypatch, capsys):
    iso([_cand(expires=int(time.time()) + 30 * DAY)])
    monkeypatch.setattr(pm, "sample_budget", lambda *a, **k: None)
    assert pm.main(["remine", "--status"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("playbook re-mine: first lapse ") and "budget unreadable" in out
