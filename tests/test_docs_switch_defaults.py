"""Issue #2189: agent-facing docs name the defaults orchestrate.sh and the code actually use."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import adapters
import capability_recurrence_check as recurrence
import paths
import runtime_ac_gate

REPO = paths.REPO_ROOT


@pytest.fixture(autouse=True)
def _fresh_tick_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for flag in (
        "ORCH_DISPATCH_LANE",
        "ORCH_RUNTIME_AC_REOPEN",
        "ORCH_RUNTIME_AC_SHADOW_BUDGET",
        "ORCH_TICK_PHASE_CONSULT",
    ):
        monkeypatch.delenv(flag, raising=False)
    monkeypatch.setattr(recurrence, "_TICK_ENV", None)
    monkeypatch.setattr(recurrence, "_TICK_ENV_DIAG", None)


def _tick_default(flag: str) -> str:
    status = recurrence.tick_env_status(refresh=True, log=False)
    assert status.get("outcome") == "ok", recurrence.tick_env_failure_message(status)
    value, source = recurrence.as_the_tick_sees_it(flag)
    assert source == "tick", f"{flag} resolved from {source!r}, not orchestrate.sh"
    assert value is not None
    return value


_WORDS = {0:"zero",1:"one",2:"two",3:"three",4:"four",5:"five",6:"six",7:"seven",8:"eight",9:"nine",10:"ten",11:"eleven",12:"twelve",13:"thirteen",14:"fourteen",15:"fifteen",16:"sixteen",17:"seventeen",18:"eighteen",19:"nineteen",20:"twenty"}

def _word(n: int) -> str:
    return _WORDS[n]


def _documents() -> dict[str, str]:
    """Each document as one line of single-spaced text, so a sentence matches across line breaks."""
    names = ("ARCHITECTURE.md", "README.md", "CLAUDE.md", "ORCHESTRATOR.md")
    # The exec mirror is flat, so the module is read from where it was imported.
    files = {n: REPO / n for n in names} | {"src/adapters.py": Path(adapters.__file__)}
    return {n: " ".join(p.read_text(encoding="utf-8").split()) for n, p in files.items()}


def _required() -> list[tuple[str, str]]:
    """The sentence each document must carry, built from the value the code has now."""
    orchestrate = (REPO / "orchestrate.sh").read_text(encoding="utf-8")
    phase = re.search(r"\$\{ORCH_TICK_PHASE_CONSULT:-(\d+)\}", orchestrate)
    assert phase and phase.group(1) == "0", "the README calls the phase consult off by default"
    assert runtime_ac_gate.reopen_policy({})["mode"] == "auto"
    lane = _tick_default("ORCH_DISPATCH_LANE")
    shadow = _tick_default("ORCH_RUNTIME_AC_SHADOW_BUDGET")
    floor = _word(runtime_ac_gate.REOPEN_EXECUTED_FLOOR)
    sweep = _word(runtime_ac_gate.DEFAULT_EXECUTION_BUDGET)
    return [
        (
            "ARCHITECTURE.md",
            "unset or `auto` allows reopen once at least `REOPEN_EXECUTED_FLOOR` "
            f"({floor}) rechecks have executed",
        ),
        ("ARCHITECTURE.md", "is the kill switch — there is no calendar expiry"),
        (
            "ARCHITECTURE.md",
            "at most `ORCH_RUNTIME_AC_SHADOW_BUDGET` disposable executions per sweep "
            f"(`{shadow}` under `orchestrate.sh`, {sweep} without the switch)",
        ),
        ("ARCHITECTURE.md", f"(default `{shadow}` in `orchestrate.sh`; {sweep} when the switch"),
        ("README.md", f"unset or `auto` reopens after {floor} executed rechecks"),
        ("README.md", "and `=0` stops it with no end date"),
        ("README.md", f"(default `{shadow}` in `orchestrate.sh`; {sweep} on calls without it)"),
        ("README.md", "off unless `ORCH_TICK_PHASE_CONSULT=1` in `orchestrate.sh`"),
        ("CLAUDE.md", f"`orchestrate.sh` defaults `ORCH_DISPATCH_LANE` to `{lane}`"),
        ("ORCHESTRATOR.md", f"(`ORCH_OFFLOAD_TIER`, default `{adapters.DEFAULT_OFFLOAD_TIER}`)"),
        ("ORCHESTRATOR.md", "cursor=metered monthly"),
        ("ORCHESTRATOR.md", "cursor(composer, metered)"),
        ("src/adapters.py", "mode None/'composer' -> Composer, `--model CURSOR_COMPOSER_MODEL`"),
    ]


_STALE = (
    "(three per sweep)",
    "defaults OFF",
    "2026-10-27",
    "reopen` defaults OFF",
    "expires after 2026-10-27",
    "free/unlimited",
    "composer, free",
)


def _faults(documents: dict[str, str], required: list[tuple[str, str]]) -> list[str]:
    missing = [f"{n}: missing {s!r}" for n, s in required if s not in documents[n]]
    stale = [f"{n}: stale {s!r}" for n, text in documents.items() for s in _STALE if s in text]
    return missing + stale


def test_the_documents_name_the_default_the_code_has() -> None:
    assert _faults(_documents(), _required()) == []


@pytest.mark.parametrize(
    ("name", "now", "stale"),
    [
        ("ARCHITECTURE.md", "unset or `auto` allows reopen", "the switch defaults OFF; `auto`"),
        ("README.md", "unset or `auto` reopens after ten", "defaults OFF and expires after 20"),
        ("README.md", "off unless `ORCH_TICK_PHASE_CONSULT=1`", "on unless it is `0`"),
        ("CLAUDE.md", "defaults `ORCH_DISPATCH_LANE` to `0`", "defaults the lane to `1`"),
        ("ORCHESTRATOR.md", "(`ORCH_OFFLOAD_TIER`, default `mid`)", "(default `full`)"),
        ("ORCHESTRATOR.md", "cursor(composer, metered)", "cursor(composer, free/unlimited)"),
    ],
)
def test_an_outdated_sentence_fails(name: str, now: str, stale: str) -> None:
    documents = _documents()
    assert now in documents[name]
    documents[name] = documents[name].replace(now, stale)
    assert any(fault.startswith(name) for fault in _faults(documents, _required()))


def test_a_changed_default_fails_until_the_documents_follow(monkeypatch) -> None:
    monkeypatch.setattr(runtime_ac_gate, "REOPEN_EXECUTED_FLOOR", 12)
    monkeypatch.setattr(adapters, "DEFAULT_OFFLOAD_TIER", "full")
    faults = _faults(_documents(), _required())
    assert {f.split(":")[0] for f in faults} == {"ARCHITECTURE.md", "README.md", "ORCHESTRATOR.md"}


def test_deliberate_break_reopen_defaults_off_fails_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    documents = _documents()
    assert _faults(documents, _required()) == []
    broken = dict(documents)
    broken["ARCHITECTURE.md"] = documents["ARCHITECTURE.md"] + " reopen defaults OFF"
    assert any("defaults OFF" in fault for fault in _faults(broken, _required()))
