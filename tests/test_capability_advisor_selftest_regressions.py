"""Hermetic regression tests for advisor selftest cleanup and prerequisite gates.

Process and network calls are blocked by the suite guard in ``tests/conftest.py``.
"""

from __future__ import annotations

import re

import advisor_hermetic
import pytest

_modules = advisor_hermetic.import_under_temporary_runtime("capability_advisor", "feedback")
advisor = _modules["capability_advisor"]
feedback = _modules["feedback"]


@pytest.mark.parametrize(
    ("surface", "selftest"),
    [
        ("t-howto", advisor._selftest_how_to_use),
        ("t-concept", advisor._selftest_how_to_use),
        ("t-contra", advisor._selftest_contraindications),
        ("t-surface", advisor._selftest_bindings),
        ("t-precond", advisor._selftest_preconditions),
    ],
)
def test_advisor_selftests_restore_existing_surface_bindings(monkeypatch, surface, selftest):
    """A selftest must restore a pre-existing binding instead of deleting it."""
    original = {"existing-capability": "must survive the isolated probe"}
    monkeypatch.setitem(advisor.SURFACE_BINDINGS, surface, original)

    selftest()

    assert advisor.SURFACE_BINDINGS[surface] == original

    # THE OPPOSITE STATE. `SURFACE_BINDINGS` is a module global, so a temporary binding that is
    # not removed again leaks into every later test in the process. Start from "no such binding"
    # and require that the selftest leaves none behind.
    monkeypatch.delitem(advisor.SURFACE_BINDINGS, surface)

    selftest()

    assert surface not in advisor.SURFACE_BINDINGS


def test_front_door_reports_missing_ledger_rows_and_returns(monkeypatch, tmp_path):
    """Missing prerequisites are reported, by name, instead of exercising a live ledger."""
    reported = []
    # `capabilities.REG` is fixed when the module is imported, so the fixture's environment
    # variables cannot move it. Point it at an empty ledger so the three rows the front door
    # needs are absent on every machine, whatever the machine's own ledger holds.
    monkeypatch.setattr(advisor.capabilities, "REG", tmp_path / "empty" / "capabilities.json")
    monkeypatch.setattr(
        advisor.env_prereq,
        "report_gaps",
        lambda name, gaps: reported.append((name, list(gaps))),
    )

    def ran_past_the_gate(*_args, **_kwargs):
        pytest.fail("the front door kept running after reporting its missing prerequisites")

    monkeypatch.setattr(advisor, "advise", ran_past_the_gate)

    assert advisor._selftest_front_door() is None

    assert [name for name, _gaps in reported] == ["capability_advisor.py front-door"]
    gaps = reported[0][1]
    assert len(gaps) == 1, gaps
    for row in ("offload", "codemod-campaign", "testgen-lane"):
        assert row in gaps[0], (row, gaps[0])


def _accepted_feedback_commands(usage: str) -> set[str]:
    body = usage.split("feedback.py", 1)[1]
    commands: set[str] = set()
    for part in body.replace("\n", " ").split("|"):
        tokens = part.strip().lstrip("[").split()
        if not tokens:
            continue
        token = tokens[0].rstrip("]")
        if token and not token.startswith("<"):
            commands.add(token)
    return commands


def test_advice_names_only_existing_feedback_commands(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "feedback.db")
    accepted = _accepted_feedback_commands(feedback._USAGE)

    texts: list[tuple[str, str]] = [
        (f"HOW_TO_USE[{cap_id}]", text) for cap_id, text in advisor.HOW_TO_USE.items()
    ]
    for surface, bindings in advisor.SURFACE_BINDINGS.items():
        for cap_id, text in bindings.items():
            texts.append((f"SURFACE_BINDINGS[{surface}][{cap_id}]", text))
    for cap_id, spec in advisor.CAPABILITY_PRECONDITIONS.items():
        for value in spec.values():
            if isinstance(value, str):
                texts.append((f"CAPABILITY_PRECONDITIONS[{cap_id}]", value))

    seen_commands: list[str] = []
    for label, text in texts:
        for match in re.finditer(r"feedback\.py\s+([^\n,;.)`]+)", text):
            for part in match.group(1).split("/"):
                tokens = part.strip().split()
                if not tokens:
                    continue
                cmd = tokens[0]
                seen_commands.append(cmd)
                assert cmd in accepted, (label, cmd, sorted(accepted))
                if cmd == "completion-events":
                    assert feedback.main([cmd, "--json"]) == 0
                    assert "feedback store:" not in capsys.readouterr().out

    assert seen_commands
