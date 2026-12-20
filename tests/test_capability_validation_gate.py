"""The tick's first gate stops only on invalid rows that can dispatch (2026-12-20).

A retired row rewritten to `shadow` by a writer running pre-2026-09-30 code failed validation, and
orchestrate.sh aborted 12 hourly ticks in a row at its first gate. These tests pin the narrowed rule:
active/canary errors still block; others are reported and never block; older results without the
field keep the old behaviour; an unreadable status is treated as able to dispatch.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import capabilities
import paths

# Never a hardcoded `src/`: the exec mirror is flat (CLAUDE.md §1), so resolve from the modules.
CLI = Path(capabilities.__file__).resolve()


def _result(*errors: dict) -> dict:
    blocking = sum(1 for e in errors if e["blocking"])
    return {
        "path": "x",
        "count": 3,
        "errors": list(errors),
        "valid": not errors,
        "blocking_errors": blocking,
        "nonblocking_errors": len(errors) - blocking,
    }


def _err(cid: str, status, blocking: bool) -> dict:
    return {
        "capability_id": cid,
        "error": "gated capability missing next_transition",
        "status": status,
        "blocking": blocking,
    }


def test_a_non_dispatching_error_is_reported_and_does_not_block():
    blocks, line = capabilities.validation_gate_line(
        _result(_err("role-adjudicator", "shadow", False))
    )
    assert blocks is False
    assert "blocking 0, non-blocking 1" in line
    assert "role-adjudicator [shadow]" in line


def test_an_active_row_error_still_blocks():
    blocks, line = capabilities.validation_gate_line(_result(_err("closer-core", "active", True)))
    assert blocks is True
    assert "blocking 1, non-blocking 0" in line


def test_drained_prints_blocking_zero():
    blocks, line = capabilities.validation_gate_line(_result())
    assert blocks is False
    assert line == "capability validation: blocking 0, non-blocking 0"


def test_a_result_from_older_code_blocks_whenever_invalid():
    blocks, _ = capabilities.validation_gate_line(
        {"valid": False, "errors": [{"capability_id": "a"}]}
    )
    assert blocks is True
    blocks, _ = capabilities.validation_gate_line({"valid": True, "errors": []})
    assert blocks is False


@pytest.mark.parametrize(
    "status,expected",
    [
        ("active", True),
        ("canary", True),
        ("shadow", False),
        ("retired", False),
        ("invented", True),
        (None, True),
        (7, True),
    ],
)
def test_validate_ledger_classifies_each_error_by_status(monkeypatch, status, expected):
    monkeypatch.setattr(capabilities, "load", lambda path, create=True: {"x": {"status": status}})

    def fail(cap, now=None):
        raise ValueError("broken")

    monkeypatch.setattr(capabilities, "validate_capability", fail)
    result = capabilities.validate_ledger(Path("unused"))
    assert result["errors"][0]["blocking"] is expected
    assert result["blocking_errors"] == (1 if expected else 0)
    assert result["valid"] is False


def test_cli_gate_exit_codes(tmp_path):
    nonblocking = tmp_path / "n.json"
    nonblocking.write_text(json.dumps(_result(_err("r", "shadow", False))))
    blocking = tmp_path / "b.json"
    blocking.write_text(json.dumps(_result(_err("r", "active", True))))
    run = lambda f: subprocess.run(  # noqa: E731
        [sys.executable, str(CLI), "validation-gate", "--from", str(f)],
        capture_output=True,
        text=True,
    )
    assert run(nonblocking).returncode == 0
    assert run(blocking).returncode == 1
    assert run(tmp_path / "missing.json").returncode == 1


def test_the_tick_consults_the_gate_before_aborting():
    text = (paths.REPO_ROOT / "orchestrate.sh").read_text()
    needle = 'capabilities.py" validation-' + "gate --from"
    assert text.count(needle) == 1
