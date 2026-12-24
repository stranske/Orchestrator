"""Governing docs must not cite missing ``src/*.py`` modules as current implementation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import paths

REPO_ROOT = paths.REPO_ROOT
SRC_MODULE_RE = re.compile(r"\bsrc/[A-Za-z0-9_]+\.py\b")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)

GOVERNING_ROOTS = (
    REPO_ROOT / "ARCHITECTURE.md",
    REPO_ROOT / "ORCHESTRATOR.md",
)


def _docs_outside_archive() -> list[Path]:
    docs = REPO_ROOT / "docs"
    if not docs.is_dir():
        return []
    return sorted(
        p
        for p in docs.rglob("*")
        if p.is_file()
        and p.suffix.lower() in {".md", ".rst", ".txt"}
        and "archive" not in p.relative_to(docs).parts
    )


@dataclass(frozen=True)
class _Section:
    title: str
    level: int
    retired: bool
    body: str


def _parse_sections(text: str) -> list[_Section]:
    matches = list(HEADING_RE.finditer(text))
    if not matches:
        return [_Section(title="", level=0, retired=False, body=text)]

    sections: list[_Section] = []
    retired_stack: list[bool] = []

    for index, match in enumerate(matches):
        level = len(match.group(1))
        title = match.group(2).strip()
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[start:end]

        while retired_stack and len(retired_stack) >= level:
            retired_stack.pop()
        is_retired = "retired" in title.casefold()
        if retired_stack:
            is_retired = is_retired or retired_stack[-1]
        retired_stack.append(is_retired)
        sections.append(_Section(title=title, level=level, retired=is_retired, body=body))

    preamble = text[: matches[0].start()]
    if preamble.strip():
        sections.insert(0, _Section(title="", level=0, retired=False, body=preamble))
    return sections


def _missing_src_modules_in_text(*, path: Path, text: str) -> list[str]:
    violations: list[str] = []
    for section in _parse_sections(text):
        if section.retired:
            continue
        for module in sorted(set(SRC_MODULE_RE.findall(section.body))):
            if "*" in module:
                continue
            if not (REPO_ROOT / module).is_file():
                violations.append(f"{path}: section {section.title!r} cites missing {module}")
    return violations


def _governing_doc_paths() -> list[Path]:
    return [*GOVERNING_ROOTS, *_docs_outside_archive()]


def test_governing_docs_do_not_present_deleted_modules_as_current() -> None:
    """ARCHITECTURE, ORCHESTRATOR, and active docs must not name absent src modules as live code."""
    problems: list[str] = []
    for path in _governing_doc_paths():
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        problems.extend(_missing_src_modules_in_text(path=path.relative_to(REPO_ROOT), text=text))
    assert not problems, "missing src modules presented as current:\n" + "\n".join(problems)
