"""Check local Python module references in current governing docs."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

import paths

# Accept repo-root and relative links. Git object references such as revision:src/module.py
# point into history, and paths below another directory do not refer to this repo's src/.
# A Markdown reference definition can place the destination directly after `]:`.
_SRC_PATH = re.compile(r"(?:(?<![\w./:-])|(?<=\]:))(?:/|(?:\.\.?/)*)src/([\w.-]+\.py)\b(?![./-]\w)")
# The pre-retirement architecture opening also uses unqualified closer module names.
_CLOSER_MODULE = re.compile(r"`(closer_\w+\.py)`")
_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
# Underlined headings take a paragraph as their title, so exclude block quotes and list items.
_UNDERLINED_HEADING = re.compile(
    r"^ {0,3}(?![>]|(?:[-+*]|\d{1,9}[.)])(?:[ \t]|$))(\S[^\n]*)\n {0,3}(=+|-+)[ \t]*$"
)
# Retirement can be a leading label or an explicit bracketed or parenthetical status.
_RETIRED = re.compile(
    r"^retired\b|^\[retired\](?:$|[ \t:])|"
    r"(?:[ \t]+\[retired\]|\((?:[^()]*,[ \t]*)?retired\b[^()]*\))(?:[ \t]+#+)?$",
    re.IGNORECASE,
)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _section_heading(line: str, next_line: str) -> tuple[int, str] | None:
    if heading := _HEADING.match(line):
        return len(heading[1]), heading[2] or ""
    if heading := _UNDERLINED_HEADING.match(f"{line}\n{next_line}"):
        return (1 if heading[2].startswith("=") else 2), heading[1].rstrip()
    return None


def _missing_modules(text: str, module_dir: Path) -> Iterator[tuple[int, str]]:
    retired_levels: list[int] = []
    fence = ""
    lines = text.splitlines()
    for line_number, line in enumerate(lines, start=1):
        next_line = lines[line_number] if line_number < len(lines) else ""
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker and (marker[1].startswith("~") or "`" not in marker[2]):
            # A backtick fence's info string cannot contain backticks.
            fence = marker[1]
        elif heading := _section_heading(line, next_line):
            level, title = heading
            while retired_levels and retired_levels[-1] >= level:
                retired_levels.pop()
            if _RETIRED.search(title):
                retired_levels.append(level)

        if retired_levels:
            continue
        modules = set(_SRC_PATH.findall(line)) | set(_CLOSER_MODULE.findall(line))
        for module in sorted(modules):
            if not (module_dir / module).is_file():
                yield line_number, f"src/{module}"


def _missing_doc_references(root: Path, module_dir: Path) -> list[str]:
    docs = root / "docs"
    documents = [root / "ARCHITECTURE.md", root / "ORCHESTRATOR.md"]
    documents.extend(
        path
        for path in sorted(docs.rglob("*"))
        if path.suffix.lower() in {".md", ".rst", ".txt"}
        and not path.is_relative_to(docs / "archive")
        and path.is_file()
    )
    return [
        f"{path.relative_to(root)}:{line}: missing {module}"
        for path in documents
        for line, module in _missing_modules(path.read_text(encoding="utf-8"), module_dir)
    ]


def test_governing_docs_do_not_present_deleted_modules_as_current() -> None:
    problems = _missing_doc_references(paths.REPO_ROOT, paths.MODULE_DIR)
    assert not problems, "Missing modules in governing docs:\n" + "\n".join(problems)


def test_restoring_architecture_closer_opening_fails_governing_docs_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = paths.REPO_ROOT
    architecture = (root / "ARCHITECTURE.md").read_text(encoding="utf-8")
    history = (root / "docs/archive/2026-12-24-architecture-history.md").read_text(encoding="utf-8")
    preamble, _, following_sections = architecture.split("\n## ", 2)
    _, old_opening, _ = history.split("\n## ", 2)
    broken_architecture = "\n## ".join((preamble, old_opening, following_sections))

    architecture_copy = tmp_path / "ARCHITECTURE.md"
    architecture_copy.write_text(architecture, encoding="utf-8")
    (tmp_path / "ORCHESTRATOR.md").write_text(
        (root / "ORCHESTRATOR.md").read_text(encoding="utf-8"), encoding="utf-8"
    )
    monkeypatch.setattr(paths, "REPO_ROOT", tmp_path)
    test_governing_docs_do_not_present_deleted_modules_as_current()

    architecture_copy.write_text(broken_architecture, encoding="utf-8")
    with pytest.raises(
        AssertionError, match=r"ARCHITECTURE\.md:\d+: missing src/closer_dispatcher\.py"
    ):
        test_governing_docs_do_not_present_deleted_modules_as_current()

    architecture_copy.write_text(architecture, encoding="utf-8")
    test_governing_docs_do_not_present_deleted_modules_as_current()


def test_governing_docs_check_current_paths_and_skip_archive(tmp_path: Path) -> None:
    (tmp_path / "live.py").touch()
    (tmp_path / "ARCHITECTURE.md").write_text("Run `src/old_arch.py`.\n", encoding="utf-8")
    (tmp_path / "ORCHESTRATOR.md").write_text("Run `src/old_ops.py`.\n", encoding="utf-8")
    guide = tmp_path / "docs" / "guides" / "current.md"
    guide.parent.mkdir(parents=True)
    guide.write_text(
        "Run [the script](../../src/old.guide.py) or `src/live.py`.\n"
        "See [the former entry point](/src/old_entry.py) and [the live one](/src/live.py).\n"
        "\n"
        "See [the retired script][old-script].\n"
        "\n"
        "[old-script]:../../src/old_reference.py\n"
        "\n"
        "History: `abc1234:src/historical.py`. External: [example](https://example.com/src/other.py).\n"
        "Vendored example: `vendor/src/another.py`.\n"
        "## Retired procedure\n"
        "Run `src/retired.py`.\n",
        encoding="utf-8",
    )
    archive = tmp_path / "docs" / "archive" / "closer" / "notes.md"
    archive.parent.mkdir(parents=True)
    archive.write_text("Run `src/archived.py`.\n", encoding="utf-8")

    assert _missing_doc_references(tmp_path, tmp_path) == [
        "ARCHITECTURE.md:1: missing src/old_arch.py",
        "ORCHESTRATOR.md:1: missing src/old_ops.py",
        "docs/guides/current.md:1: missing src/old.guide.py",
        "docs/guides/current.md:2: missing src/old_entry.py",
        "docs/guides/current.md:6: missing src/old_reference.py",
    ]


def test_retired_heading_exempts_only_its_own_section(tmp_path: Path) -> None:
    (tmp_path / "live.py").touch()
    text = (
        "## Retired runtime (`src/old.py`)\n"
        "### Child section\n"
        "Run `src/old.py`.\n"
        "## Current runtime replacing the retired closer\n"
        "   ~~~~markdown\n"
        "## Retired heading in an example\n"
        "   ~~~~\n"
        "Run `src/live.py` and `src/missing.py`.\n"
        "## Legacy migration (built 2026-06-19, retired 2026-11-08)\n"
        "Run `src/old_migration.py`.\n"
        "##\n"
        "Run `src/missing_after_retirement.py`.\n"
    )
    assert list(_missing_modules(text, tmp_path)) == [
        (8, "src/missing.py"),
        (12, "src/missing_after_retirement.py"),
    ]


def test_invalid_backtick_fence_does_not_hide_current_heading(tmp_path: Path) -> None:
    text = (
        "## Retired runtime\n"
        "Run `src/old.py`.\n"
        "```markdown `example`\n"
        "## Current runtime\n"
        "Run `src/missing.py`.\n"
    )

    assert list(_missing_modules(text, tmp_path)) == [(5, "src/missing.py")]


def test_bracketed_retirement_labels_scope_retirement(tmp_path: Path) -> None:
    text = (
        "## [Retired] Closer runtime\n"
        "Run `src/old_runtime.py`.\n"
        "## Closer deployment [retired] ##\n"
        "Run `src/old_deployment.py`.\n"
        "## [Retired](archive/closer/README.md) contracts and current runtime\n"
        "Run `src/missing.py`.\n"
    )

    assert list(_missing_modules(text, tmp_path)) == [(6, "src/missing.py")]


def test_underlined_headings_scope_retirement(tmp_path: Path) -> None:
    text = (
        "Closer runtime (retired)\n"
        "========================\n"
        "Run `src/old.py`.\n"
        "\n"
        "Deployment\n"
        "----------\n"
        "Run `src/old_deployment.py`.\n"
        "\n"
        "Current runtime\n"
        "===============\n"
        "Run `src/missing.py`.\n"
    )

    assert list(_missing_modules(text, tmp_path)) == [(11, "src/missing.py")]
