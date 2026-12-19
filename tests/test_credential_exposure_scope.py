"""The exposure scan's scope (owner decision 2026-12-12): package caches and pytest temp dirs are not
read, at any depth, and every report names what was skipped; ORCH_CREDENTIAL_EXPOSURE_FULL=1 reads
everything again. The rest of the tree is read exactly as before."""

from __future__ import annotations

import shutil

import pytest

import credential_redaction as cr

HAS_RG = shutil.which("rg") is not None


def _tree(tmp_path):
    token = cr._minted_for_test("ghp_", ("Sc0pe" * 6)[:30])
    root = tmp_path / "agent-runtime"
    files = {
        "cursor/.cache/uv/pkg/leak.txt": token,  # package cache: skipped
        ".cache/top.txt": token,  # skipped at the root too
        "cursor/tmp/pytest-of-teacher/pytest-1/test_x0/out.log": token,  # pytest temp: skipped
        "cursor/config/chats/store.db": token,  # an agent store: read
        "codex/sessions/rollout.jsonl": token,  # read
        "cursor/cachefile.txt": token,  # a FILE named like a cache is still read
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"x {text}\n")
    return root


@pytest.fixture(autouse=True)
def _no_secret_files(monkeypatch, tmp_path):
    monkeypatch.setenv(cr.SECRET_FILES_ENV, str(tmp_path / "no-such-secret"))
    monkeypatch.delenv(cr.EXPOSURE_FULL_SCAN_ENV, raising=False)


def _modes():
    return [False, True] if HAS_RG else [False]


@pytest.mark.parametrize("use_rg", _modes(), ids=lambda v: "rg" if v else "python")
def test_caches_and_pytest_temp_dirs_are_not_read_and_are_named(tmp_path, use_rg):
    root = _tree(tmp_path)
    rep = cr.exposure_report({"agent-runtime": root}, use_rg=use_rg)
    assert rep["other_github_tokens"]["files"] == 3, rep
    assert rep["roots"]["agent-runtime"]["exposed_files"] == 3
    named = {p.removeprefix(str(root) + "/") for p in rep["skipped"]["dirs"]}
    assert named == {".cache", "cursor/.cache", "cursor/tmp/pytest-of-teacher"}
    text = "\n".join(cr.format_lines(rep))
    assert "NOT READ (owner scope decision 2026-12-12" in text
    assert "package caches" in text and "pytest temp dirs" in text
    assert cr.EXPOSURE_FULL_SCAN_ENV in text


@pytest.mark.parametrize("use_rg", _modes(), ids=lambda v: "rg" if v else "python")
def test_the_full_scan_switch_reads_everything_and_says_so(monkeypatch, tmp_path, use_rg):
    monkeypatch.setenv(cr.EXPOSURE_FULL_SCAN_ENV, "1")
    root = _tree(tmp_path)
    rep = cr.exposure_report({"agent-runtime": root}, use_rg=use_rg)
    assert rep["other_github_tokens"]["files"] == 6, rep
    assert rep["skipped"]["patterns"] == {} and rep["skipped"]["dirs"] == []
    assert "skipped: nothing (full scan" in "\n".join(cr.format_lines(rep))


def test_a_skipped_directory_deeper_than_the_naming_depth_is_still_skipped(tmp_path):
    token = cr._minted_for_test("ghp_", ("D33p" * 8)[:30])
    root = tmp_path / "r"
    deep = root / "a" / "b" / "c" / "d" / "e" / ".cache" / "f.txt"
    deep.parent.mkdir(parents=True)
    deep.write_text(token + "\n")
    rep = cr.exposure_report({"r": root}, use_rg=False)
    assert rep["other_github_tokens"]["files"] == 0
    assert rep["skipped"]["dirs"] == []  # beyond the naming depth; the report says "and any deeper"
    assert "and any deeper" in "\n".join(cr.format_lines(rep))
