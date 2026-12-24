"""Gate fallback parsing for issue #1998 product-contract acceptance (issue #1998)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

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

_DEFAULT_BASE_REF = "origin/main"


def _git_ref_available(repo: Path, ref: str) -> bool:
    return (
        subprocess.run(
            ["git", "rev-parse", "--verify", ref],
            cwd=repo,
            capture_output=True,
        ).returncode
        == 0
    )


def _deliberate_break_base_ref(repo: Path) -> str:
    """Return a ref verify_spec can archive; python-ci shards use shallow PR checkouts."""
    if _git_ref_available(repo, _DEFAULT_BASE_REF):
        return _DEFAULT_BASE_REF
    if os.environ.get("GITHUB_ACTIONS") == "true":
        fetched = subprocess.run(
            [
                "git",
                "fetch",
                "--depth=1",
                "origin",
                "main:refs/remotes/origin/main",
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if fetched.returncode == 0 and _git_ref_available(repo, _DEFAULT_BASE_REF):
            return _DEFAULT_BASE_REF
    pytest.skip(
        "origin/main is not available in this checkout (shallow clone without base ref); "
        "the Gate deliberate-break job owns verify_spec with a full fetch"
    )


def test_issue1998_fallback_marker_targets_contract_and_named_test() -> None:
    spec = mod.parse_deliberate_break_spec(_ISSUE_1998_ACCEPTANCE)
    assert spec is not None
    assert (
        spec.test_id
        == "tests/test_product_contract.py::test_every_contract_function_names_an_existing_command"
    )
    assert spec.test_file == "tests/test_product_contract.py"
    assert spec.break_file == "docs/PRODUCT_CONTRACT.md"


def test_issue1998_named_test_passes_on_head() -> None:
    repo = Path(__file__).resolve().parents[1]
    spec = mod.parse_deliberate_break_spec(_ISSUE_1998_ACCEPTANCE)
    assert spec is not None
    result = mod.verify_spec(
        spec,
        base=_deliberate_break_base_ref(repo),
        head="HEAD",
        cwd=repo,
        enforce_tamper=False,
    )
    assert result["verdict"] == mod.VERDICT_PASS
    assert result["reason"] == "head-passed-base-failed"
