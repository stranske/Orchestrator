"""Issue #2189: agent-facing docs name the defaults orchestrate.sh and the code actually use."""

from __future__ import annotations

import re

import pytest

import adapters
import capability_recurrence_check as recurrence
import paths
import runtime_ac_gate

REPO = paths.REPO_ROOT

_PARA_SPLIT = re.compile(r"\n\s*\n")


def _paragraph_containing(text: str, needle: str) -> str:
    for block in _PARA_SPLIT.split(text):
        if needle in block:
            return block.strip()
    raise AssertionError(f"no paragraph contains {needle!r}")


def _list_item_containing(text: str, needle: str) -> str:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if needle in line:
            item = [line]
            for follow in lines[index + 1 :]:
                if follow.startswith("- **") or follow.startswith("##"):
                    break
                if follow.strip() == "" and item[-1].strip() == "":
                    break
                item.append(follow)
            return "\n".join(item).strip()
    raise AssertionError(f"no list item contains {needle!r}")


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


def test_the_documents_name_the_default_the_code_has() -> None:
    dispatch_default = _tick_default("ORCH_DISPATCH_LANE")
    shadow_budget = _tick_default("ORCH_RUNTIME_AC_SHADOW_BUDGET")
    orchestrate_sh = (REPO / "orchestrate.sh").read_text(encoding="utf-8")
    phase_match = re.search(r"\$\{ORCH_TICK_PHASE_CONSULT:-(\d+)\}", orchestrate_sh)
    assert phase_match, "orchestrate.sh must declare ORCH_TICK_PHASE_CONSULT default"
    phase_consult = phase_match.group(1)
    reopen_floor = str(runtime_ac_gate.REOPEN_EXECUTED_FLOOR)
    reopen_default = runtime_ac_gate.reopen_policy({})["mode"]
    assert reopen_default == "auto"
    offload_tier = adapters.DEFAULT_OFFLOAD_TIER

    arch = (REPO / "ARCHITECTURE.md").read_text(encoding="utf-8")
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    claude = (REPO / "CLAUDE.md").read_text(encoding="utf-8")
    orchestrator = (REPO / "ORCHESTRATOR.md").read_text(encoding="utf-8")
    adapters_src = (paths.MODULE_DIR / "adapters.py").read_text(encoding="utf-8")

    reopen_para = _paragraph_containing(arch, "ORCH_RUNTIME_AC_REOPEN")
    assert "defaults OFF" not in reopen_para, "ARCHITECTURE must not claim reopen defaults OFF"
    assert reopen_floor in reopen_para or "ten" in reopen_para
    assert "REOPEN_EXECUTED_FLOOR" in reopen_para
    assert "auto" in reopen_para.lower() or "unset" in reopen_para.lower()
    assert "`0`" in reopen_para or "=0" in reopen_para or "kill switch" in reopen_para.lower()
    assert "no calendar expiry" in reopen_para.lower() or "no end date" in reopen_para.lower()

    reopen_readme = _paragraph_containing(readme, "reopen_policy")
    assert "defaults OFF" not in reopen_readme
    assert reopen_floor in reopen_readme or "ten" in reopen_readme
    assert "no end date" in reopen_readme.lower()
    shadow_readme = _paragraph_containing(readme, "ORCH_RUNTIME_AC_SHADOW_BUDGET")
    assert shadow_budget in shadow_readme

    ingest_para = _paragraph_containing(arch, "ORCH_RUNTIME_AC_SHADOW_BUDGET")
    assert shadow_budget in ingest_para
    assert "orchestrate.sh" in ingest_para
    assert "12" in ingest_para
    assert "three" in ingest_para

    sweep_para = _paragraph_containing(arch, "disposable executions per sweep")
    assert str(runtime_ac_gate.DEFAULT_EXECUTION_BUDGET) in sweep_para or "three" in sweep_para

    fleet_para = _paragraph_containing(claude, "ORCH_DISPATCH_LANE")
    assert dispatch_default == "0"
    assert "ORCH_DISPATCH_LANE" in fleet_para
    assert "0" in fleet_para or "off" in fleet_para.lower()
    if "heartbeat" in fleet_para.lower():
        assert "ORCH_DISPATCH_LANE=1" in fleet_para or "dispatch lane" in fleet_para.lower()

    capacity_line = next(
        line for line in orchestrator.splitlines() if "cursor=" in line or "cursor " in line.lower()
    )
    assert "free/unlimited" not in capacity_line
    assert "metered" in capacity_line.lower()

    table_para = _paragraph_containing(orchestrator, "| mechanical ")
    assert "cursor(composer, free)" not in orchestrator
    assert "free/unlimited" not in orchestrator
    assert "free)" not in table_para or "metered" in table_para

    offload_doc = _paragraph_containing(orchestrator, "ORCH_OFFLOAD_TIER")
    assert offload_tier in offload_doc or "DEFAULT_OFFLOAD_TIER" in offload_doc

    tick_consult = _list_item_containing(readme, "sub-surfaced by phase")
    assert phase_consult == "0"
    assert "ORCH_TICK_PHASE_CONSULT" in tick_consult
    assert "every tick" not in tick_consult.lower()

    adapters_header = adapters_src.split('"""', 2)[1]
    assert "free/unlimited" not in adapters_header
    assert "metered" in adapters_header
    assert "metered" in _paragraph_containing(adapters_src, "cursor: mode None")


def test_deliberate_break_reopen_defaults_off_fails_the_guard() -> None:
    """Acceptance #2189: stale 'defaults OFF' reopen wording must fail the doc guard."""
    arch = (REPO / "ARCHITECTURE.md").read_text(encoding="utf-8")
    reopen_para = _paragraph_containing(arch, "ORCH_RUNTIME_AC_REOPEN")
    broken = reopen_para.replace("unset or", "defaults OFF; unset or", 1)
    with pytest.raises(AssertionError, match="defaults OFF"):
        assert "defaults OFF" not in broken, "ARCHITECTURE must not claim reopen defaults OFF"
