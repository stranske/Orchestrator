"""Gate fallback parsing for issue #1998 product-contract acceptance (issue #1998)."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest


def _deliberate_break_base_ref(repo: Path) -> str:
    """Gate jobs fetch ``upstream/main``; pytest shards only have ``origin/main``."""
    for ref in ("upstream/main", "origin/main"):
        probe = subprocess.run(
            ["git", "rev-parse", "--verify", ref],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0:
            return ref
    pytest.skip("need upstream/main or origin/main for base replay")


# verify_spec archives and mutates tracked contract files; keep off parallel xdist workers.
pytestmark = pytest.mark.xdist_group("product_contract_disk")

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_deliberate_break.py"
_SPEC = importlib.util.spec_from_file_location("check_deliberate_break", _SCRIPT)
assert _SPEC and _SPEC.loader
mod = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = mod
_SPEC.loader.exec_module(mod)

_ISSUE_1998_ACCEPTANCE = """
### Acceptance Criteria
- [ ] Named test: `tests/test_product_contract.py::test_every_contract_function_names_an_existing_command` reads `docs/PRODUCT_CONTRACT.md` and asserts that each function names a module that exists in `src` and an expected result.
- [ ] Deliberate-break → revert: rename one command in the contract to a missing module, confirm that named test FAILS, then revert.
"""

_ANCHOR_FALLBACK_ACCEPTANCE = """
### Acceptance Criteria
- [ ] Named test: `tests/test_product_contract.py` with `test_every_contract_function_names_an_existing_command`
- [ ] Deliberate-break → revert: rename one command in the contract to a missing module, confirm that named test FAILS, then revert.
"""

_ISSUE_2173_ACCEPTANCE = """
### Acceptance Criteria
- Named test: `tests/test_durability_review_followup.py::test_a_repair_named_in_the_real_reply_is_matched` uses a saved reply.
- Deliberate break, then revert: compare the short name again and confirm that the first test fails, then restore it.

`src/durability_sweep.py:1812-1818` compares owner/login with the run repository.
"""


def test_issue1998_fallback_marker_targets_contract_and_named_test() -> None:
    spec = mod.parse_deliberate_break_spec(_ISSUE_1998_ACCEPTANCE)
    assert spec is not None
    assert (
        spec.test_id
        == "tests/test_product_contract.py::test_every_contract_function_names_an_existing_command"
    )
    assert spec.test_file == "tests/test_product_contract.py"


def test_issue1998_anchor_fallback_parses_file_and_test_with_clause() -> None:
    """When Named test: only has a file, use 'with' clause for the test name."""
    spec = mod.parse_deliberate_break_spec(_ANCHOR_FALLBACK_ACCEPTANCE)
    assert spec is not None
    assert (
        spec.test_id
        == "tests/test_product_contract.py::test_every_contract_function_names_an_existing_command"
    )
    assert spec.test_file == "tests/test_product_contract.py"


def test_issue2173_break_target_is_durability_sweep() -> None:
    """Short-name deliberate breaks target src/, not the named pytest file (#2173)."""
    spec = mod.parse_deliberate_break_spec(_ISSUE_2173_ACCEPTANCE)
    assert spec is not None
    assert spec.break_file == "src/durability_sweep.py"


def test_issue2173_base_replay_includes_fixtures_so_break_is_behavioral() -> None:
    """Saved gh fixtures live only on HEAD; base replay must copy them (#2173)."""
    repo = Path(__file__).resolve().parent.parent
    spec = mod.parse_deliberate_break_spec(_ISSUE_2173_ACCEPTANCE)
    assert spec is not None
    result = mod.verify_spec(
        spec,
        base=_deliberate_break_base_ref(repo),
        head="HEAD",
        cwd=repo,
        enforce_tamper=False,
    )
    assert result["verdict"] == mod.VERDICT_PASS, result
    base_out = (result.get("base_stdout") or "") + (result.get("base_stderr") or "")
    assert "refresh with: gh issue view" not in base_out, base_out
    assert "assert broke" in base_out or "AssertionError" in base_out, base_out


def test_issue1998_named_test_parsing() -> None:
    """The named test nodeid from the acceptance spec parses correctly."""
    spec = mod.parse_deliberate_break_spec(_ISSUE_1998_ACCEPTANCE)
    assert spec is not None
    assert (
        spec.test_id
        == "tests/test_product_contract.py::test_every_contract_function_names_an_existing_command"
    )
    assert spec.test_file == "tests/test_product_contract.py"


@pytest.mark.xfail(
    strict=False,
    reason=(
        "stranske/Workflows#6392: the synced parser (template_sync: exact) picks the test file; "
        "#2064 fixed this only in this repo's copy, which the template sync replaces"
    ),
)
def test_issue1998_break_target_is_the_contract() -> None:
    spec = mod.parse_deliberate_break_spec(_ISSUE_1998_ACCEPTANCE)
    assert spec is not None
    assert spec.break_file == "docs/PRODUCT_CONTRACT.md"
