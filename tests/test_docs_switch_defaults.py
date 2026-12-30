"""Issue #2189: agent-facing docs name the defaults orchestrate.sh and the code actually use."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import adapters
import capability_recurrence_check as recurrence
import capacity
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


_WORDS = {3: "three", 10: "ten", 12: "twelve"}


def _read_raw() -> dict[str, str]:
    names = ("ARCHITECTURE.md", "README.md", "CLAUDE.md", "ORCHESTRATOR.md")
    # The exec mirror is flat, so the module is read from where it was imported.
    files = {n: REPO / n for n in names} | {"src/adapters.py": Path(adapters.__file__)}
    return {n: p.read_text(encoding="utf-8") for n, p in files.items()}


def _documents() -> dict[str, str]:
    """Each document as one line of single-spaced text, so a sentence matches across line breaks."""
    return {n: " ".join(text.split()) for n, text in _read_raw().items()}


def _paragraph_flat(text: str, anchor: str) -> str | None:
    for block in re.split(r"\n\s*\n", text):
        flat = " ".join(block.split())
        if anchor in flat:
            return flat
    return None


def _required() -> list[tuple[str, str]]:
    """The sentence each document must carry, built from the value the code has now."""
    orchestrate = (REPO / "orchestrate.sh").read_text(encoding="utf-8")
    phase = re.search(r"\$\{ORCH_TICK_PHASE_CONSULT:-(\d+)\}", orchestrate)
    assert phase and phase.group(1) == "0", "the README calls the phase consult off by default"
    assert runtime_ac_gate.reopen_policy({})["mode"] == "auto"
    lane = _tick_default("ORCH_DISPATCH_LANE")
    shadow = _tick_default("ORCH_RUNTIME_AC_SHADOW_BUDGET")
    floor = _WORDS[runtime_ac_gate.REOPEN_EXECUTED_FLOOR]
    sweep = _WORDS[runtime_ac_gate.DEFAULT_EXECUTION_BUDGET]
    cursor_model = capacity.AGENTS["cursor"]["model"]
    cursor_window = capacity.AGENTS["cursor"]["window"]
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
        (
            "CLAUDE.md",
            f"default `ORCH_DISPATCH_LANE={lane}` there is no heartbeat",
        ),
        ("ORCHESTRATOR.md", f"(`ORCH_OFFLOAD_TIER`, default `{adapters.DEFAULT_OFFLOAD_TIER}`)"),
        ("ORCHESTRATOR.md", f"cursor={cursor_model} {cursor_window}"),
        ("ORCHESTRATOR.md", f"cursor(composer, {cursor_model})"),
        (
            "ORCHESTRATOR.md",
            f"{cursor_model}/flat cross-family eyes first",
        ),
        (
            "ORCHESTRATOR.md",
            f"{cursor_model}/flat seats (cursor(composer) {cursor_model}, vibe flat) do those",
        ),
        (
            "src/adapters.py",
            f"'composer' ({cursor_model} subscription",
        ),
        (
            "src/adapters.py",
            "mode None/'composer' -> Composer, `--model CURSOR_COMPOSER_MODEL` "
            f"({cursor_model})",
        ),
    ]


_STALE = (
    "(three per sweep)",
    "reopen defaults OFF",
    "reopen` defaults OFF",
    "expires after 2026-10-27",
    "free/unlimited",
    "composer, free",
)

_STALE_ORCHESTRATOR = ("free seats",)

_REOPEN_ANCHOR = "ORCH_RUNTIME_AC_REOPEN=1` forces reopen"
_INGEST_ANCHOR = "executions per ingest"
_SWEEP_ANCHOR = "disposable executions per sweep"
_TICK_PHASE_ANCHOR = "off unless `ORCH_TICK_PHASE_CONSULT=1` in `orchestrate.sh`"
_README_RUNTIME_ANCHOR = "runtime_ac_gate.reopen_policy"
_OFFLOAD_ANCHOR = "an offload takes"
# ORCHESTRATOR.md passages that are one source line each: (line anchor, words in its sentence).
_ORCHESTRATOR_LINES = (
    ("codex/claude default OK + 429-shed", "cursor="),
    ("| mechanical (format", "cursor(composer, "),
    ("| review (advisory", "eyes first"),
    ("Never give it small/mechanical/polish work", "flat seats"),
)


def _paragraph_required(raw: dict[str, str], required: list[tuple[str, str]]) -> list[str]:
    """Check required substrings in the paragraph each anchor names, not only the whole file."""
    faults: list[str] = []
    need: dict[str, list[str]] = {}
    for name, sentence in required:
        need.setdefault(name, []).append(sentence)

    arch = raw["ARCHITECTURE.md"]
    ingest = _paragraph_flat(arch, _INGEST_ANCHOR)
    sweep = _paragraph_flat(arch, _SWEEP_ANCHOR)
    reopen = _paragraph_flat(arch, _REOPEN_ANCHOR)
    arch_by_para = {
        "ingest": (ingest, [s for s in need["ARCHITECTURE.md"] if "when the switch" in s]),
        "sweep": (
            sweep,
            [s for s in need["ARCHITECTURE.md"] if "disposable executions per sweep" in s],
        ),
        "reopen": (
            reopen,
            [s for s in need["ARCHITECTURE.md"] if "allows reopen" in s or "kill switch" in s],
        ),
    }
    for label, (para, sentences) in arch_by_para.items():
        if para is None:
            faults.append(f"ARCHITECTURE.md: missing {label} paragraph")
            continue
        for sentence in sentences:
            if sentence not in para:
                faults.append(f"ARCHITECTURE.md: {label} paragraph missing {sentence!r}")
        if label == "reopen" and "defaults OFF" in para:
            faults.append("ARCHITECTURE.md: reopen paragraph stale 'defaults OFF'")

    readme = raw["README.md"]
    tick_para = _paragraph_flat(readme, _TICK_PHASE_ANCHOR)
    runtime_para = _paragraph_flat(readme, _README_RUNTIME_ANCHOR)
    if tick_para is None:
        faults.append("README.md: missing tick-phase paragraph")
    else:
        for sentence in need["README.md"]:
            if "off unless" in sentence and sentence not in tick_para:
                faults.append(f"README.md: tick-phase paragraph missing {sentence!r}")
    if runtime_para is None:
        faults.append("README.md: missing runtime-AC paragraph")
    else:
        for sentence in need["README.md"]:
            if _TICK_PHASE_ANCHOR not in sentence and sentence not in runtime_para:
                faults.append(f"README.md: runtime-AC paragraph missing {sentence!r}")

    claude = raw["CLAUDE.md"]
    dispatch_para = _paragraph_flat(claude, "defaults `ORCH_DISPATCH_LANE` to")
    heartbeat_para = _paragraph_flat(claude, "default `ORCH_DISPATCH_LANE=")
    if dispatch_para is None:
        faults.append("CLAUDE.md: missing dispatch-lane default paragraph")
    else:
        for sentence in need["CLAUDE.md"]:
            if "defaults `ORCH_DISPATCH_LANE`" in sentence and sentence not in dispatch_para:
                faults.append(f"CLAUDE.md: dispatch paragraph missing {sentence!r}")
    if heartbeat_para is None:
        faults.append("CLAUDE.md: missing heartbeat paragraph")
    else:
        for sentence in need["CLAUDE.md"]:
            if "there is no heartbeat" in sentence and sentence not in heartbeat_para:
                faults.append(f"CLAUDE.md: heartbeat paragraph missing {sentence!r}")

    offload_para = _paragraph_flat(raw["ORCHESTRATOR.md"], _OFFLOAD_ANCHOR)
    if offload_para is None:
        faults.append("ORCHESTRATOR.md: missing offload paragraph")
    else:
        for sentence in need["ORCHESTRATOR.md"]:
            if "ORCH_OFFLOAD_TIER" in sentence and sentence not in offload_para:
                faults.append(f"ORCHESTRATOR.md: offload paragraph missing {sentence!r}")

    for anchor, words in _ORCHESTRATOR_LINES:
        line = next((ln for ln in raw["ORCHESTRATOR.md"].splitlines() if anchor in ln), "")
        (sentence,) = (s for s in need["ORCHESTRATOR.md"] if words in s)
        if sentence not in line:
            faults.append(f"ORCHESTRATOR.md: line {anchor!r} missing {sentence!r}")

    module_para = _paragraph_flat(raw["src/adapters.py"], "cursor has TWO modes")
    build_para = _paragraph_flat(raw["src/adapters.py"], "cursor: mode None")
    if module_para is None:
        faults.append("src/adapters.py: missing module docstring paragraph")
    else:
        for sentence in need["src/adapters.py"]:
            if sentence.startswith("'composer'") and sentence not in module_para:
                faults.append(f"src/adapters.py: module docstring missing {sentence!r}")
    if build_para is None:
        faults.append("src/adapters.py: missing build_command cursor paragraph")
    else:
        for sentence in need["src/adapters.py"]:
            if "CURSOR_COMPOSER_MODEL" in sentence and sentence not in build_para:
                faults.append(f"src/adapters.py: build_command docstring missing {sentence!r}")

    return faults


def _faults(
    documents: dict[str, str],
    required: list[tuple[str, str]],
    *,
    raw: dict[str, str] | None = None,
) -> list[str]:
    raw = dict(_read_raw() if raw is None else raw)
    missing = [f"{n}: missing {s!r}" for n, s in required if s not in documents[n]]
    stale = [f"{n}: stale {s!r}" for n, text in documents.items() for s in _STALE if s in text]
    stale += [
        f"ORCHESTRATOR.md: stale {s!r}"
        for s in _STALE_ORCHESTRATOR
        if s in documents["ORCHESTRATOR.md"]
    ]
    return missing + stale + _paragraph_required(raw, required)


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
    monkeypatch.setitem(capacity.AGENTS["cursor"], "model", "free")
    faults = _faults(_documents(), _required())
    assert {f.split(":")[0] for f in faults} == {
        "ARCHITECTURE.md",
        "README.md",
        "ORCHESTRATOR.md",
        "src/adapters.py",
    }


def test_deliberate_break_reopen_defaults_off_fails_the_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    documents = _documents()
    assert _faults(documents, _required()) == []
    raw = _read_raw()
    blocks = re.split(r"\n\s*\n", raw["ARCHITECTURE.md"])
    broken_blocks: list[str] = []
    for block in blocks:
        flat = " ".join(block.split())
        if _REOPEN_ANCHOR in flat:
            block = block.rstrip() + " defaults OFF"
        broken_blocks.append(block)
    broken_arch = "\n\n".join(broken_blocks)
    raw_broken = dict(raw)
    raw_broken["ARCHITECTURE.md"] = broken_arch
    broken = dict(documents)
    broken["ARCHITECTURE.md"] = " ".join(broken_arch.split())
    assert "unset or" in broken["ARCHITECTURE.md"]
    assert any("defaults OFF" in fault for fault in _faults(broken, _required(), raw=raw_broken))
