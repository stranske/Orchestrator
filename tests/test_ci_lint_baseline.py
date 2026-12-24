"""The lint baseline's scratch tree must preserve tracked binary files without edits.

DELIBERATE BREAK -> REVERT, issue #2021 (2026-12-24): changing
``dry: dict[str, Any] = dict(lag, ...)`` to ``dry = dict(lag, ...)`` in
``src/capabilities.py`` made ``test_gate_mypy_src_has_no_blocking_errors`` fail with
``blocking == 1``; reverting restored ``blocking == 0``.
"""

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


def test_gate_mypy_src_has_no_blocking_errors():
    """Reproduce typecheck-mypy on src (sync PR #1967 baseline had three blocking errors in two files)."""
    pytest.importorskip("mypy")
    result = baseline.measure_mypy()
    assert result["blocking"] == 0, result
    assert result.get("setup_abort") is not True
    # docs/evidence/issue-1968/measurement.json recorded var-annotated, arg-type and type-var
    # in src/capabilities.py and src/value_chain_monitor.py under MyPy 2.5.0.
    assert result["by_code"] == {}, result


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
