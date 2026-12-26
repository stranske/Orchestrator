#!/usr/bin/env python3
"""Issue #1998 deliberate-break receipt: break PRODUCT_CONTRACT check command, then restore."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "docs" / "PRODUCT_CONTRACT.md"
NAMED_TEST = (
    "tests/test_product_contract.py::test_every_contract_function_names_an_existing_command"
)
# One anchored mutation: rename the section-1 check command to a missing src module.
_BREAK_FROM = "**Check:** `python3 src/capacity.py`"
_BREAK_TO = "**Check:** `python3 src/__issue1998_deliberate_break_missing__.py`"


def _run_named_test() -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            NAMED_TEST,
            "-q",
            "-m",
            "not slow",
            "-o",
            "addopts=",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )


def verify_deliberate_break() -> dict[str, object]:
    if not CONTRACT.is_file():
        raise FileNotFoundError(CONTRACT)
    original = CONTRACT.read_text(encoding="utf-8")
    if original.count(_BREAK_FROM) != 1:
        raise RuntimeError(f"{CONTRACT}: break anchor must occur exactly once")

    baseline = _run_named_test()
    if baseline.returncode != 0:
        raise RuntimeError(
            "baseline named test must pass before deliberate break\n"
            f"{baseline.stdout}\n{baseline.stderr}"
        )

    broken_text = original.replace(_BREAK_FROM, _BREAK_TO, 1)
    try:
        CONTRACT.write_text(broken_text, encoding="utf-8")
        broken = _run_named_test()
    finally:
        CONTRACT.write_text(original, encoding="utf-8")

    if CONTRACT.read_text(encoding="utf-8") != original:
        raise RuntimeError(f"{CONTRACT}: failed to restore contract after deliberate break")
    if broken.returncode == 0:
        raise RuntimeError(
            "named test must fail when check command cites a missing src module\n"
            f"{broken.stdout}\n{broken.stderr}"
        )
    if broken.returncode != 1:
        raise RuntimeError(
            f"named test must exit with code 1 (test failure), got {broken.returncode}\n"
            f"{broken.stdout}\n{broken.stderr}"
        )

    restored = _run_named_test()
    if restored.returncode != 0:
        raise RuntimeError(
            "named test must pass after contract restoration\n"
            f"{restored.stdout}\n{restored.stderr}"
        )

    return {
        "named_test": NAMED_TEST,
        "break_file": str(CONTRACT.relative_to(ROOT)),
        "baseline_exit": baseline.returncode,
        "broken_exit": broken.returncode,
        "restored_exit": restored.returncode,
        "verdict": "pass",
    }


def main() -> int:
    try:
        receipt = verify_deliberate_break()
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(receipt, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
