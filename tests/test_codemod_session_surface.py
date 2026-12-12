"""codemod-campaign must be OFFERED where a session asks to ship one change across several repos.

Measured 2026-12-10 over 90 days of fleet issues and merged PRs: six mechanical changes across >=3
repos, two of them shipped by sessions as hand PRs with no issue (an LLM slot-pin bump in 8 repos, a
LangSmith API migration in 3). The capability was bound only to opener/repo-audit surfaces, and on the
session surface `orchestrate` (22 consults in those 90 days) it was neither bound nor offerable: with
no PR named, its `repeated_pattern` precondition read "no title, labels or size" and withheld it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import capabilities
import capability_advisor as ca

ORCHESTRATE_BOUND = (
    "abcd-experiment",
    "codemod-campaign",
    "offload",
    "role-decomposer",
    "role-prompt",
    "role-redirect",
    "role-triage",
    "windowed-capacity-policy",
)

# The two measured session-PR changes, phrased as a session would hand them to the orchestrate skill.
FLEET_CHANGE_TASKS = (
    "Update the Anthropic slot pin to claude-sonnet-5-5 in 8 fleet repos: the same change in each repo",
    "Migrate deprecated LangSmith reads to SmithDB v2 across the fleet "
    "(Counter_Risk, Pension-Data, Ready)",
)


def _ledger(tmp_path: Path) -> Path:
    path = tmp_path / "capabilities.json"
    rows = {}
    for name in ORCHESTRATE_BOUND:
        row = capabilities._blank_capability(name)
        row["status"] = "generated"
        rows[name] = row
    capabilities.save(rows, path)
    return path


def _ids(result: dict) -> list[str]:
    return [entry["capability_id"] for entry in result["capabilities"]]


@pytest.mark.parametrize("task", FLEET_CHANGE_TASKS)
def test_a_fleet_change_session_task_gets_codemod_campaign_in_its_top_three(
    tmp_path, monkeypatch, task
):
    monkeypatch.setattr(ca, "PR_FACTS_FETCH", lambda *a, **k: None)
    result = ca.advise(
        task, surface="orchestrate", skill="orchestrate", record=False, path=_ledger(tmp_path)
    )
    assert "codemod" in result["task_types"], result["task_types"]
    assert "codemod-campaign" in _ids(result)[:3], _ids(result)
    entry = next(e for e in result["capabilities"] if e["capability_id"] == "codemod-campaign")
    assert entry["bound"] is True
    assert entry["pr_requirement_met"] is True
    assert entry["pr_requirement_evidence"].endswith("(task text)")
    assert "codemod-campaign" not in [row["capability_id"] for row in result["fact_missing"]]


def test_a_session_task_that_is_not_a_fleet_change_still_withholds_it(tmp_path, monkeypatch):
    """Text evaluation offers only on a POSITIVE answer; silence keeps the withhold."""
    monkeypatch.setattr(ca, "PR_FACTS_FETCH", lambda *a, **k: None)
    result = ca.advise(
        "Hand off this 200-page research read to a cheap agent and summarise it",
        surface="orchestrate",
        skill="orchestrate",
        record=False,
        path=_ledger(tmp_path),
    )
    assert "codemod-campaign" not in _ids(result), _ids(result)
    assert "codemod-campaign" in [row["capability_id"] for row in result["fact_missing"]]


@pytest.mark.parametrize(
    "task",
    (
        # Review of #1695: fleet SCOPE alone is not a fleet CHANGE.
        "Run a fleet-wide security audit without changing code",
        # Review of #1695 (second pass): a NEGATED change verb is not intent.
        "Run a fleet-wide security audit; do not change code",
        # Follow-up of #1695: the negation governs its clause, not a 3-word window.
        "Run a fleet-wide security audit; do not make any code changes",
        # Review of #1695: "bulk" must not match inside "bulkhead".
        "Implement a bulkhead for the HTTP client",
    ),
)
def test_scope_without_change_intent_and_substring_hits_keep_the_withhold(
    tmp_path, monkeypatch, task
):
    monkeypatch.setattr(ca, "PR_FACTS_FETCH", lambda *a, **k: None)
    result = ca.advise(
        task, surface="orchestrate", skill="orchestrate", record=False, path=_ledger(tmp_path)
    )
    assert "codemod-campaign" not in _ids(result), (task, _ids(result))
    assert "codemod-campaign" in [row["capability_id"] for row in result["fact_missing"]]


def test_the_pre_pr_surface_never_evaluates_matching_campaign_text(tmp_path, monkeypatch):
    """`opener:start` is pre-PR: its text (and its `#N`, the issue) is never read as PR facts, even
    when it says exactly what the orchestrate surface accepts. A regression that forwarded the
    issue text there would set pr_requirement_met; no PR may be fetched either."""
    fetched = []
    monkeypatch.setattr(ca, "PR_FACTS_FETCH", lambda *a, **k: fetched.append(a) or {"title": "x"})
    result = ca.advise(
        "stranske/Ready#752: update the Anthropic slot pin, the same change across the fleet",
        surface="opener:start",
        skill="opener:start",
        repository="stranske/Ready",
        record=False,
        path=_ledger(tmp_path),
    )
    assert fetched == []
    entry = next(e for e in result["capabilities"] if e["capability_id"] == "codemod-campaign")
    assert entry["pr_requirement_met"] is None
    assert "(task text)" not in str(entry.get("pr_requirement_evidence") or "")


def test_the_binding_is_on_a_surface_a_caller_actually_names():
    """A binding to an unconsulted surface is no binding (admission requirement 9)."""
    assert "codemod-campaign" in ca.binding_for("orchestrate")
    assert "orchestrate" in ca.CONSULT_SITES
    assert ca.binding_for("orchestrate")["codemod-campaign"].strip()


def test_one_signal_tuple_feeds_the_classifier_and_the_probe():
    """The two readers of fleet-campaign language share ONE tuple, so they cannot drift."""
    for signal in ca.FLEET_CAMPAIGN_SIGNALS:
        assert signal in ca.TASK_SIGNALS["codemod"], signal
        assert signal in ca.PATTERN_KEYWORDS, signal
    assert ca.TEXT_EVALUABLE_PR_FACTS == frozenset({"repeated_pattern"})
    # Only a fact the probe can answer from words is text-evaluable; PR size never is.
    assert "nontrivial_change" not in ca.TEXT_EVALUABLE_PR_FACTS


def test_a_negation_in_another_clause_does_not_cancel_the_change():
    """Clause scope cuts both ways: "do not touch the tests" negates only its own clause."""
    ok, evidence = ca._text_repeated_pattern("Bump ruff across the fleet; do not touch the tests")
    assert ok is True, evidence
    assert "'bump'" in evidence
