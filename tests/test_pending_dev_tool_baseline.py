"""Replay the strict baseline against the dev-tool pins proposed by sync PR #1578."""

import json

import test_ci_gate_config as gate
from scripts import ci_lint_baseline as collector

PROPOSED_PINS = """\
BLACK_VERSION=26.10.1
RUFF_VERSION=0.17.6
ISORT_VERSION=9.0.2
DOCFORMATTER_VERSION=1.7.8
MYPY_VERSION=2.4.1
PYTEST_VERSION=9.2.0
PYTEST_COV_VERSION=7.1.0
PYTEST_XDIST_VERSION=3.8.0
COVERAGE_VERSION=7.18.0
"""


def test_baseline_accepts_measured_sync_pr_1578_toolchain(tmp_path, monkeypatch):
    gate.require_checkout()
    pin_file = tmp_path / "autofix-versions.env"
    pin_file.write_text(PROPOSED_PINS, encoding="utf-8")
    monkeypatch.setattr(gate, "PINS", pin_file)
    monkeypatch.setattr(collector, "PIN_FILE", pin_file)
    monkeypatch.delenv(gate.BASELINE_REPORT_ENV, raising=False)

    gate.test_baseline_was_measured_with_the_pinned_versions()

    record = gate.BASELINE_DOC.parent / "evidence" / "issue-1622" / "measurement.json"
    report = json.loads(record.read_text(encoding="utf-8"))["report"]
    pins = collector.read_pins()
    assert report["pins"] == pins
    assert report["installed_versions"] == {
        tool: pins[f"{tool.upper().replace('-', '_')}_VERSION"] for tool in gate._NINE_TOOLS
    }
    assert report["problems"] == []
