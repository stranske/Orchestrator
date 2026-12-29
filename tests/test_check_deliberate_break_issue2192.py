"""Gate fallback parsing for issue #2192 local-loop acceptance."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.xdist_group("product_contract_disk")

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_deliberate_break.py"
_SPEC = importlib.util.spec_from_file_location("check_deliberate_break", _SCRIPT)
assert _SPEC and _SPEC.loader
mod = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = mod
_SPEC.loader.exec_module(mod)

_ISSUE_2192_ACCEPTANCE = """
#### Acceptance criteria
- [x] Named test: `tests/test_local_loop.py::test_a_repaired_gate_clears_the_stop` hands a pull request over for an unrunnable check.
- [x] Deliberate break, then revert: leave the version of the gate out of the comparison and confirm that `test_a_repaired_gate_clears_the_stop` fails, then restore it.

In `evidence()` (`src/local_loop.py:1143`) keep the result for the commit and the version of the gate together.
"""


def test_issue2192_break_target_is_local_loop() -> None:
    spec = mod.parse_deliberate_break_spec(_ISSUE_2192_ACCEPTANCE)
    assert spec is not None
    assert spec.break_file == "src/local_loop.py"
    assert spec.test_id == "tests/test_local_loop.py::test_a_repaired_gate_clears_the_stop"


def test_issue2192_skips_when_pr_does_not_touch_targets() -> None:
    spec = mod.parse_deliberate_break_spec(_ISSUE_2192_ACCEPTANCE)
    assert spec is not None
    repo = Path(__file__).resolve().parent.parent
    result = mod.verify_spec(spec, base="origin/main", head="HEAD", cwd=repo)
    assert result["verdict"] == mod.VERDICT_SKIPPED
    assert result["reason"] == "deliberate-break-targets-unchanged-on-pr"