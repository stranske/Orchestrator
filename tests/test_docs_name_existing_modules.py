"""Check local Python module references in current governing docs."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import paths

# A Git object reference such as revision:src/module.py points into history.
_SRC_PATH = re.compile(r"(?<![\w./:-])(?:\.\.?/)*src/([\w-]+\.py)\b(?![./-]\w)")
# The pre-retirement architecture opening also uses unqualified closer module names.
_CLOSER_MODULE = re.compile(r"`(closer_\w+\.py)`")
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*$")
_RETIRED = re.compile(r"\bretired\b", re.IGNORECASE)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _missing_modules(text: str, module_dir: Path) -> Iterator[tuple[int, str]]:
    retired_levels: list[int] = []
    fence = ""
    for line_number, line in enumerate(text.splitlines(), start=1):
        marker = _FENCE.match(line)
        if marker:
            delimiter, suffix = marker.groups()
            if not fence:
                fence = delimiter
            elif delimiter.startswith(fence) and not suffix.strip():
                fence = ""
        elif not fence and (heading := _HEADING.match(line)):
            level = len(heading[1])
            while retired_levels and retired_levels[-1] >= level:
                retired_levels.pop()
            if _RETIRED.search(heading[2]):
                retired_levels.append(level)

        if retired_levels:
            continue
        modules = set(_SRC_PATH.findall(line)) | set(_CLOSER_MODULE.findall(line))
        for module in sorted(modules):
            if not (module_dir / module).is_file():
                yield line_number, f"src/{module}"


def test_governing_docs_do_not_present_deleted_modules_as_current() -> None:
    root = paths.REPO_ROOT
    docs = root / "docs"
    documents = [root / "ARCHITECTURE.md", root / "ORCHESTRATOR.md"]
    documents.extend(
        path
        for path in sorted(docs.rglob("*"))
        if path.suffix.lower() in {".md", ".rst", ".txt"}
        and not path.is_relative_to(docs / "archive")
        and path.is_file()
    )
    problems = [
        f"{path.relative_to(root)}:{line}: missing {module}"
        for path in documents
        for line, module in _missing_modules(path.read_text(encoding="utf-8"), paths.MODULE_DIR)
    ]
    assert not problems, "Missing modules in governing docs:\n" + "\n".join(problems)


def test_retired_heading_exempts_only_its_own_section(tmp_path: Path) -> None:
    (tmp_path / "live.py").touch()
    text = (
        "## Retired runtime (`src/old.py`)\n"
        "### Child section\n"
        "Run `src/old.py`.\n"
        "## Current runtime\n"
        "   ~~~~markdown\n"
        "## Retired heading in an example\n"
        "   ~~~~\n"
        "Run `src/live.py` and `src/missing.py`.\n"
    )
    assert list(_missing_modules(text, tmp_path)) == [(8, "src/missing.py")]
