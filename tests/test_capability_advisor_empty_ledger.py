"""An empty or missing capability ledger is named as the reason, never blamed on the task (#1993)."""

from __future__ import annotations

import json

import advisor_hermetic
import pytest

_modules = advisor_hermetic.import_under_temporary_runtime("capabilities", "capability_advisor")
capabilities = _modules["capabilities"]
advisor = _modules["capability_advisor"]

# One text the keyword classifier recognises (codemod) and one it does not: they reach the two
# different no-match branches, and both used to read as "nothing applies to this task".
TEXTS = (
    "apply the same change to every repo in the fleet",
    "zzqx unclassifiable words",
)


def _ledger(tmp_path, kind):
    path = tmp_path / "capabilities.json"
    if kind == "empty":
        path.write_text(
            json.dumps({"schema_version": capabilities.SCHEMA_VERSION, "capabilities": {}}),
            encoding="utf-8",
        )
    return path


@pytest.mark.parametrize("text", TEXTS)
@pytest.mark.parametrize("kind", ["empty", "missing"])
def test_empty_ledger_is_named_as_the_reason(tmp_path, kind, text):
    path = _ledger(tmp_path, kind)
    assert path.exists() is (kind == "empty")

    result = advisor.advise(text, record=False, path=path, maturity={})

    assert result["coverage"]["ledger_count"] == 0
    assert result["useful"] is False
    reason = result["reason"]
    assert f"capability ledger is {kind}" in reason
    assert str(path) in reason
    assert "could not classify" not in reason
    assert "no capability declares a trigger" not in reason
