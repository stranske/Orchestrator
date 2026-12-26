"""PRODUCT_CONTRACT.md names real src modules and check commands (issue #1998)."""

from __future__ import annotations

import re
import subprocess
import sys

import pytest

import paths

# Gate shards run pytest -n 4; the wiring-script test mutates PRODUCT_CONTRACT.md on disk.
pytestmark = pytest.mark.xdist_group("product_contract_disk")

REPO_ROOT = paths.REPO_ROOT
CONTRACT_PATH = REPO_ROOT / "docs" / "PRODUCT_CONTRACT.md"
# Checkout keeps modules in src/; the exec mirror is flat (paths.MODULE_DIR == REPO_ROOT there).
MODULE_DIR = paths.MODULE_DIR

_SECTION = re.compile(r"^##\s+(\d+)\.\s+.+$", re.MULTILINE)
_MODULE = re.compile(r"^\*\*Module:\*\*\s+`([^`]+\.py)`\s*$", re.MULTILINE)
_CHECK = re.compile(r"^\*\*Check:\*\*\s+(.+)$", re.MULTILINE)
_EXPECTED = re.compile(r"^\*\*Expected result:\*\*\s+(.+)$", re.MULTILINE)
_SRC_MODULE_IN_TEXT = re.compile(r"src/([A-Za-z0-9_]+\.py)")


def _contract_sections(text: str) -> list[tuple[int, str]]:
    hits = list(_SECTION.finditer(text))
    assert len(hits) == 11, f"expected 11 numbered sections, got {len(hits)}"
    sections: list[tuple[int, str]] = []
    for idx, match in enumerate(hits):
        start = match.end()
        end = hits[idx + 1].start() if idx + 1 < len(hits) else len(text)
        sections.append((int(match.group(1)), text[start:end]))
    return sections


_NEXT_FIELD = re.compile(r"^\*\*[^*\n]+:\*\*", re.MULTILINE)


def _field(pattern: re.Pattern[str], body: str, label: str) -> str:
    """Return a field's full block: from its value to the next `**...:**` field or section end."""
    found = pattern.search(body)
    assert found, f"missing {label} in section body:\n{body[:200]}"
    rest = body[found.start(1) :]
    following = _NEXT_FIELD.search(rest)
    block = rest[: following.start()] if following else rest
    return " ".join(block.split())


def parse_product_contract(text: str) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for number, body in _contract_sections(text):
        module_match = _MODULE.search(body)
        assert module_match, f"missing Module in section body:\n{body[:200]}"
        module = module_match.group(1)
        check = _field(_CHECK, body, "Check")
        expected = _field(_EXPECTED, body, "Expected result")
        rows.append(
            {
                "number": str(number),
                "module": module,
                "command": check,
                "expected": expected,
            }
        )
    return rows


def assert_contract_entries_valid(entries: list[dict[str, str]]) -> None:
    """Raise AssertionError when a row cites a missing src module or check command."""
    assert len(entries) == 11
    for row in entries:
        module = row["module"]
        assert module.endswith(".py") and "/" not in module, module
        module_path = MODULE_DIR / module
        assert (
            module_path.is_file()
        ), f"contract #{row['number']} missing {module_path.relative_to(REPO_ROOT)}"

        command = row["command"]
        assert re.search(
            rf"\bsrc/{re.escape(module)}(?!\w)", command
        ), f"contract #{row['number']} check must name src/{module}: {command!r}"

        for cited in _SRC_MODULE_IN_TEXT.findall(command):
            cited_path = MODULE_DIR / cited
            assert (
                cited_path.is_file()
            ), f"contract #{row['number']} check cites missing src/{cited}: {command!r}"

        expected = row["expected"]
        assert len(expected) >= 40, f"contract #{row['number']} expected result too short"


def test_parse_product_contract_finds_eleven_rows() -> None:
    rows = parse_product_contract(CONTRACT_PATH.read_text(encoding="utf-8"))
    assert [row["number"] for row in rows] == [str(n) for n in range(1, 12)]
    assert {row["module"] for row in rows} >= {
        "capacity.py",
        "router.py",
        "merge_guard.py",
        "durability_sweep.py",
    }
    by_num = {row["number"]: row for row in rows}
    assert "--surface keepalive" in by_num["7"]["command"]
    assert "observability_dashboard.py" in by_num["8"]["command"]
    assert "dry-run by default" in by_num["5"]["command"].replace("\n", " ")


def test_every_contract_function_names_an_existing_command() -> None:
    """Each product function must cite an existing src module and a check command that names it."""
    text = CONTRACT_PATH.read_text(encoding="utf-8")
    entries = parse_product_contract(text)
    for row in entries:
        for key in ("module", "command", "expected"):
            assert row[key].strip(), f"contract #{row['number']} empty {key}"
    assert_contract_entries_valid(entries)


def test_issue1998_deliberate_break_script_mutates_contract_then_restores() -> None:
    """Deliberate-break receipt: break a check command on disk, named test fails, file restored (#1998)."""
    script = REPO_ROOT / "scripts" / "verify_product_contract_wiring.py"
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert '"broken_exit": 1' in proc.stdout
    assert '"restored_exit": 0' in proc.stdout
    assert '"verdict": "pass"' in proc.stdout


def test_verify_deliberate_break_raises_on_nonzero_collection_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """verify_deliberate_break raises RuntimeError when broken test exits with code 2 (collection error)."""
    import importlib.util

    script_path = REPO_ROOT / "scripts" / "verify_product_contract_wiring.py"
    spec = importlib.util.spec_from_file_location("verify_product_contract_wiring", script_path)
    assert spec and spec.loader
    verify_product_contract_wiring = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = verify_product_contract_wiring
    spec.loader.exec_module(verify_product_contract_wiring)

    original = CONTRACT_PATH.read_text(encoding="utf-8")
    # Mock _run_named_test to return success for baseline, then returncode 2 for broken
    baseline_result = subprocess.CompletedProcess(
        args=["pytest"],
        returncode=0,
        stdout="",
        stderr="",
    )
    broken_result = subprocess.CompletedProcess(
        args=["pytest"],
        returncode=2,
        stdout="Collection error occurred",
        stderr="Error: collection failed",
    )
    call_count = [0]

    def mock_run_named_test() -> subprocess.CompletedProcess[str]:
        call_count[0] += 1
        return baseline_result if call_count[0] == 1 else broken_result

    monkeypatch.setattr(verify_product_contract_wiring, "_run_named_test", mock_run_named_test)
    with pytest.raises(RuntimeError, match="named test must exit with code 1"):
        verify_product_contract_wiring.verify_deliberate_break()

    # Assert the contract file is unchanged after the exception
    assert CONTRACT_PATH.read_text(encoding="utf-8") == original


def test_every_contract_function_fails_on_missing_module_field() -> None:
    """Deliberate-break guard: a missing Module must fail validation (issue #1998)."""
    text = CONTRACT_PATH.read_text(encoding="utf-8")
    broken = text.replace(
        "**Module:** `capacity.py`",
        "**Module:** `__issue1998_missing_module__.py`",
        1,
    )
    entries = parse_product_contract(broken)
    with pytest.raises(AssertionError, match=r"missing .*__issue1998_missing_module__\.py"):
        assert_contract_entries_valid(entries)


def test_every_contract_function_fails_on_missing_command_module() -> None:
    """Deliberate-break guard: a check command citing a missing src module must fail (#1998)."""
    text = CONTRACT_PATH.read_text(encoding="utf-8")
    broken = text.replace(
        "**Check:** `python3 src/capacity.py`",
        "**Check:** `python3 src/__issue1998_missing_command_module__.py`",
        1,
    )
    entries = parse_product_contract(broken)
    with pytest.raises(AssertionError, match=r"__issue1998_missing_command_module__"):
        assert_contract_entries_valid(entries)


def test_every_contract_function_fails_on_missing_continuation_command_module() -> None:
    """Deliberate-break guard: a missing src module on a continuation line must fail (#1998)."""
    text = CONTRACT_PATH.read_text(encoding="utf-8")
    anchor = '`python3 src/capability_advisor.py "fix flaky test" --surface keepalive --json`'
    assert text.count(anchor) == 1
    broken = text.replace(anchor, "`python3 src/__issue1998_missing_continuation__.py`", 1)
    entries = parse_product_contract(broken)
    with pytest.raises(AssertionError, match=r"__issue1998_missing_continuation__"):
        assert_contract_entries_valid(entries)


def test_every_contract_function_requires_exact_module_reference() -> None:
    """A prefix match such as src/capacity_extra.py must not satisfy Module capacity.py."""
    entries = parse_product_contract(CONTRACT_PATH.read_text(encoding="utf-8"))
    entries[0]["command"] = "python3 src/capacity_extra.py"
    with pytest.raises(AssertionError, match=r"check must name src/capacity\.py"):
        assert_contract_entries_valid(entries)
