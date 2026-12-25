"""The lint baseline's scratch tree must preserve tracked binary files without edits."""

import subprocess
from pathlib import Path

import pytest
from scripts import ci_lint_baseline as baseline


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            *args,
        ],
        check=True,
        capture_output=True,
    )


@pytest.mark.parametrize(
    "payload", [b"\x00\x8b\xff\xfe\r\ntracked binary\x00", b"line 1\r\nline 2\r\n"]
)
def test_scratch_copy_preserves_binary_head_and_leaves_checkout_untouched(
    tmp_path, monkeypatch, payload
):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "asset.bin").write_bytes(payload)
    (repo / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "asset.bin", "module.py")
    _git(repo, "commit", "-qm", "binary fixture")
    (repo / "module.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "untracked.py").write_text("VALUE = 3\n", encoding="utf-8")
    monkeypatch.setattr(baseline, "REPO", repo)

    with baseline._scratch_copy() as scratch:
        scratch_path = Path(scratch)
        assert (scratch_path / "asset.bin").read_bytes() == payload
        assert (scratch_path / "module.py").read_text(encoding="utf-8") == "VALUE = 1\n"
        assert not (scratch_path / "untracked.py").exists()
        (scratch_path / "module.py").write_text("VALUE = 4\n", encoding="utf-8")

    assert not scratch_path.exists()
    assert (repo / "asset.bin").read_bytes() == payload
    assert (repo / "module.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert (repo / "untracked.py").read_text(encoding="utf-8") == "VALUE = 3\n"


def test_scratch_copy_reports_archive_failure_and_cleans_up(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    monkeypatch.setattr(baseline, "REPO", repo)
    monkeypatch.setattr(baseline.tempfile, "tempdir", str(tmp_path))

    with pytest.raises(SystemExit, match="git archive HEAD failed:"):
        baseline._scratch_copy()

    assert not list(tmp_path.glob("ci-lint-baseline-*"))


def test_scratch_copy_preserves_extraction_error_and_cleans_up(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "tracked.txt").write_text("tracked\n")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-qm", "archive succeeds")
    monkeypatch.setattr(baseline, "REPO", repo)
    monkeypatch.setattr(baseline.tempfile, "tempdir", str(tmp_path))
    original_run = subprocess.run
    failure = subprocess.CalledProcessError(2, ["tar", "-x"])
    archive_succeeded = False

    def run(command, **kwargs):
        nonlocal archive_succeeded
        if command[0] == "tar":
            assert archive_succeeded
            assert kwargs["input"]
            assert kwargs["check"] is True
            raise failure
        result = original_run(command, **kwargs)
        assert command == ["git", "archive", "HEAD"]
        archive_succeeded = result.returncode == 0
        return result

    monkeypatch.setattr(baseline.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError) as caught:
        baseline._scratch_copy()
    assert caught.value is failure
    assert archive_succeeded
    assert not list(tmp_path.glob("ci-lint-baseline-*"))


def test_issue_2021_mypy_failure_codes_are_counted(monkeypatch):
    """Issue #2021 verbatim finding: three codes in two files under MyPy 2.5.0."""
    output = (
        'src/capabilities.py:6213: error: Need type annotation for "dry"  [var-annotated]\n'
        "src/value_chain_monitor.py:5544: error: Argument 1 to "
        '"int" has incompatible type "str | int | Any | None"; expected '
        '"str | Buffer | SupportsInt | SupportsIndex"  [arg-type]\n'
        "src/value_chain_monitor.py:5565: error: Value of type variable "
        '"SupportsRichComparisonT" of "min" cannot be "str | int | Any | None"  '
        "[type-var]\n"
        "Found 3 errors in 2 files (checked 169 source files)\n"
    )
    monkeypatch.setattr(
        baseline, "_run", lambda command: subprocess.CompletedProcess(command, 1, output)
    )
    monkeypatch.setattr(baseline, "_measure_behind_exempt_list", lambda target: (0, 0))
    result = baseline.measure_mypy()
    assert result["blocking"] == 3, result
    assert result["files"] == 2, result
    assert result["by_code"] == {"arg-type": 1, "type-var": 1, "var-annotated": 1}


def test_mypy_success_notes_are_not_blocking_findings(monkeypatch):
    output = (
        "src/example.py:1: note: Consider checking untyped bodies [annotation-unchecked]\n"
        "Success: no issues found in 121 source files\n"
    )
    monkeypatch.setattr(
        baseline, "_run", lambda command: subprocess.CompletedProcess(command, 0, output)
    )
    monkeypatch.setattr(baseline, "_measure_behind_exempt_list", lambda target: (0, 0))
    result = baseline.measure_mypy()
    assert result["blocking"] == 0
    assert result["by_code"] == {}


def test_strict_collection_rejects_every_unmeasured_package(monkeypatch):
    import importlib.metadata

    import pytest

    names = {
        "black",
        "ruff",
        "isort",
        "docformatter",
        "mypy",
        "pytest",
        "pytest-cov",
        "pytest-xdist",
        "coverage",
    }
    pins = {name.upper().replace("-", "_") + "_VERSION": "1.2.3" for name in names}
    monkeypatch.setattr(baseline, "read_pins", lambda: pins)
    monkeypatch.setattr(baseline, "installed_version", lambda tool: "1.2.3")
    monkeypatch.setattr(baseline, "MEASURERS", {})
    for changed in names:
        monkeypatch.setattr(
            importlib.metadata,
            "version",
            lambda name, changed=changed: "9.9.9" if name == changed else "1.2.3",
        )
        with pytest.raises(SystemExit):
            baseline.collect(strict=True)
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "1.2.3")
    assert baseline.collect(strict=True)["problems"] == []


def _sample_report(
    *,
    ruff: str = "0.18.0",
    problems: list[str] | None = None,
    installed_override: dict[str, str] | None = None,
) -> dict:
    pins = {key: ruff if key == "RUFF_VERSION" else "1.0.0" for key in baseline.REQUIRED_PIN_KEYS}
    installed = {
        tool: pins[key] for tool, key in zip(baseline.REQUIRED_TOOLS, baseline.REQUIRED_PIN_KEYS)
    }
    if installed_override:
        installed.update(installed_override)
    return {
        "pins": pins,
        "installed_versions": installed,
        "checks": [
            {
                "check": "lint-ruff",
                "blocking": 0,
                "blocking_unit": "findings",
                "drainable": 0,
            },
            {
                "check": "lint-format",
                "blocking": 0,
                "blocking_unit": "files",
                "drainable": 0,
            },
            {
                "check": "typecheck-mypy",
                "blocking": 0,
                "blocking_unit": "errors",
                "drainable": 0,
            },
            {
                "check": "coverage",
                "blocking": 0,
                "blocking_unit": "startup errors",
                "drainable": 0,
            },
        ],
        "problems": [] if problems is None else problems,
    }


def test_report_mismatch_accepts_clean_matching_report_and_rejects_defects():
    report = _sample_report()
    pins = report["pins"]
    assert baseline.report_mismatch(report, pins) is None

    with_problem = _sample_report(problems=["ruff mismatch"])
    assert "problem" in (baseline.report_mismatch(with_problem, pins) or "")

    differing_pins = {**pins, "RUFF_VERSION": "0.19.0"}
    assert "RUFF_VERSION pinned 0.19.0, reported 0.18.0" in (
        baseline.report_mismatch(report, differing_pins) or ""
    )

    bad_installed = _sample_report(installed_override={"ruff": "0.17.0"})
    assert "installed versions differ" in (baseline.report_mismatch(bad_installed, pins) or "")

    extra_null_pin = {**report, "pins": {**pins, "EXTRA_VERSION": None}}
    assert "EXTRA_VERSION" in (baseline.report_mismatch(extra_null_pin, pins) or "")

    extra_pin = {**report, "pins": {**pins, "EXTRA_VERSION": "1.0.0"}}
    assert "EXTRA_VERSION" in (baseline.report_mismatch(extra_pin, pins) or "")


def test_update_baseline_doc_prepends_block_and_is_idempotent(tmp_path):
    doc = tmp_path / "CI_LINT_BASELINE.md"
    doc.write_text(
        "# Gate python-ci baseline\n\n"
        "## Older measurement — 2026-12-01\n\n"
        "<!-- measured-with: black=1.0.0 ruff=0.17.0 isort=1.0.0 docformatter=1.0.0 "
        "mypy=1.0.0 pytest=1.0.0 pytest-cov=1.0.0 pytest-xdist=1.0.0 coverage=1.0.0 -->\n",
        encoding="utf-8",
    )
    report = _sample_report(ruff="0.18.0")

    changed = baseline.update_baseline_doc(
        doc,
        report,
        measured_date="2026-12-24",
        source_sha="abcdef123456",
        python_version="3.14.0",
    )
    assert changed is True
    text = doc.read_text(encoding="utf-8")
    assert baseline.doc_matches_pins(text, report["pins"]) is True
    assert text.index("ruff=0.18.0") < text.index("ruff=0.17.0")
    assert "`abcdef123456`" in text

    # Second call with the same pins is a no-op.
    assert (
        baseline.update_baseline_doc(
            doc,
            report,
            measured_date="2026-12-24",
            source_sha="abcdef123456",
            python_version="3.14.0",
        )
        is False
    )
    assert doc.read_text(encoding="utf-8") == text


def test_update_baseline_doc_refuses_report_with_problems(tmp_path):
    doc = tmp_path / "CI_LINT_BASELINE.md"
    doc.write_text("# Gate python-ci baseline\n", encoding="utf-8")
    bad_report = _sample_report(problems=["mypy missing"])

    with pytest.raises(ValueError, match="problem"):
        baseline.update_baseline_doc(
            doc,
            bad_report,
            measured_date="2026-12-24",
            source_sha="abcdef123456",
        )
    assert doc.read_text(encoding="utf-8") == "# Gate python-ci baseline\n"


def test_cli_update_doc_from_saved_report(tmp_path):
    import json

    report = _sample_report(ruff="0.18.5")
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    doc = tmp_path / "CI_LINT_BASELINE.md"
    doc.write_text("# Gate python-ci baseline\n\n## Previous\n", encoding="utf-8")

    rc = baseline.main(
        [
            "--report",
            str(report_path),
            "--update-doc",
            str(doc),
            "--source-sha",
            "1234567890ab",
            "--date",
            "2026-12-24",
        ]
    )
    assert rc == 0
    assert baseline.doc_matches_pins(doc.read_text(encoding="utf-8"), report["pins"]) is True
