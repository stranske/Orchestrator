"""Only the deployed copy writes its declarations into the machine's live capability ledger.

On 2026-12-24 `capability_recurrence_check.py --selftest`, run in an unmerged branch, retired two
rows in production before the code that retires them was merged.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

import capabilities
import env_prereq
import paths

GATE = sorted(capabilities.KNOWN_GATES)[0]


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A home directory with a deployed copy and a live ledger that lacks every declared row."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".codex" / "orchestrator-mirror").mkdir(parents=True)
    ledger = tmp_path / ".codex" / "orchestrator" / "capabilities.json"
    ledger.parent.mkdir()
    capabilities._write_ledger_unlocked(ledger, {})
    return ledger


def _as(monkeypatch, shape):
    monkeypatch.setattr(env_prereq, "exec_mirror_shape", lambda: shape)


def test_a_checkout_sees_its_declarations_and_stores_none(machine, monkeypatch):
    _as(monkeypatch, None)
    before = machine.read_bytes()
    assert GATE in capabilities.load(machine)
    assert machine.read_bytes() == before


def test_a_checkout_does_not_create_a_missing_live_ledger(machine, monkeypatch):
    machine.unlink()
    _as(monkeypatch, None)
    assert set(capabilities.declared_row_ids()) <= set(capabilities.load(machine))
    assert not machine.exists()
    _as(monkeypatch, "flat, not a repository")
    capabilities.load(machine)
    assert GATE in capabilities.load(machine, create=False)


def test_the_deployed_copy_stores_them(machine, monkeypatch):
    _as(monkeypatch, "flat, not a repository")
    capabilities.load(machine)
    assert GATE in capabilities.load(machine, create=False)


def test_a_private_ledger_or_a_machine_with_no_deployed_copy_is_never_refused(
    machine, monkeypatch, tmp_path
):
    _as(monkeypatch, None)
    assert capabilities.declaration_write_refusal(tmp_path / "copy.json") is None
    (tmp_path / ".codex" / "orchestrator-mirror").rmdir()
    assert capabilities.declaration_write_refusal(machine) is None


def test_a_link_to_the_live_ledger_is_the_live_ledger(machine, monkeypatch, tmp_path):
    _as(monkeypatch, None)
    link = tmp_path / "link.json"
    link.symlink_to(machine)
    assert capabilities.declaration_write_refusal(link)


def test_an_expiry_is_still_stored_and_brings_no_declaration_with_it(machine, monkeypatch):
    _as(monkeypatch, None)
    row = capabilities._blank_capability("old-row")
    row.update(status="generated", expiry=1)
    capabilities._write_ledger_unlocked(machine, {"old-row": row})
    capabilities.load(machine)
    stored = capabilities.load(machine, create=False)
    assert stored["old-row"]["status"] == "retired"
    assert set(stored) == {"old-row"}


def test_seeding_from_a_checkout_says_why_nothing_was_written(machine, monkeypatch):
    _as(monkeypatch, None)
    report = capabilities.seed_declared(machine)
    assert GATE in report["missing"] and report["seeded"] == []
    line = capabilities.format_seed_report(report)
    assert "NOT SEEDED" in line and "only the deployed copy" in line


@pytest.mark.skipif(paths.MODULE_DIR.name != "src", reason="needs a checkout: src/ layout absent")
def test_a_plain_load_from_a_checkout_leaves_the_live_ledger_alone(machine, tmp_path):
    """The leaking call as an agent makes it: a real process, no ledger override set."""
    env = {
        k: v for k, v in os.environ.items() if k not in ("ORCH_CAPABILITIES_PATH", "ORCH_STATE_DIR")
    }
    env.update(HOME=str(tmp_path), PYTHONPATH=str(paths.MODULE_DIR))
    env["ORCH_LOCAL_RUNTIME"] = str(machine.parent)
    code = "import capabilities, sys; sys.exit(0 if len(capabilities.load()) else 3)"
    run = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr[-800:]
    assert json.loads(machine.read_text())["capabilities"] == {}
