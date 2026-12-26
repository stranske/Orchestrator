"""Governing docs must not cite missing ``src/*.py`` modules as current implementation."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

import paths

REPO_ROOT = paths.REPO_ROOT
MODULE_DIR = paths.MODULE_DIR
SRC_MODULE_RE = re.compile(r"\bsrc/[A-Za-z0-9_]+\.py\b")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^ {0,3}(```+|~~~+)")

GOVERNING_ROOTS = (
    REPO_ROOT / "ARCHITECTURE.md",
    REPO_ROOT / "ORCHESTRATOR.md",
)

_CURRENT_CLOSER_HEADING = re.compile(r"^## Local closer \(outside this tree\)\n", re.MULTILINE)
_WHERE_PIPELINE_HEADING = re.compile(r"^## Where this sits in the larger pipeline", re.MULTILINE)
_RETIRED_CLOSER_HEADING = re.compile(r"^## Status-driven local closer\n", re.MULTILINE)
_RETIRED_TICK_HEADING = re.compile(r"^## Retired tick and hook design notes", re.MULTILINE)
_ARCHIVED_HISTORY_REF = "origin/main:docs/archive/2026-12-24-architecture-history.md"
# Gate python-ci checkouts use fetch-depth 1, so ``origin/main`` is usually absent. The fixture
# is the CI source of truth; when ``origin/main`` is reachable locally, it must agree.
_PRE_RETIREMENT_CLOSER_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "architecture_pre_retirement_closer_opening.md"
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
    heading_spans: list[tuple[int, int, int, str]] = []
    in_fence = False
    fence_char: str | None = None
    offset = 0
    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        fence_match = _FENCE_RE.match(stripped)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
            elif fence_char is not None and marker[0] == fence_char:
                in_fence = False
                fence_char = None
        elif not in_fence:
            heading_match = HEADING_RE.match(stripped)
            if heading_match:
                level = len(heading_match.group(1))
                title = heading_match.group(2).strip()
                line_start = offset
                heading_end = offset + heading_match.end()
                heading_spans.append((line_start, heading_end, level, title))
        offset += len(line)

    if not heading_spans:
        return [_Section(title="", level=0, retired=False, body=text)]

    sections: list[_Section] = []
    retired_stack: list[tuple[int, bool]] = []

    for index, (_start, heading_end, level, title) in enumerate(heading_spans):
        body_start = heading_end
        if index + 1 < len(heading_spans):
            body_end = heading_spans[index + 1][0]
        else:
            body_end = len(text)
        body = text[body_start:body_end]

        while retired_stack and retired_stack[-1][0] >= level:
            retired_stack.pop()
        is_retired = "retired" in title.casefold()
        if retired_stack:
            is_retired = is_retired or retired_stack[-1][1]
        retired_stack.append((level, is_retired))
        sections.append(_Section(title=title, level=level, retired=is_retired, body=body))

    preamble = text[: heading_spans[0][0]]
    if preamble.strip():
        sections.insert(0, _Section(title="", level=0, retired=False, body=preamble))
    return sections


def _resolve_src_module(module: str, *, module_dir: Path = MODULE_DIR) -> Path:
    """Resolve ``src/<name>.py`` in both checkout (``src/``) and flat exec-mirror layouts."""
    return module_dir / module.removeprefix("src/")


def _missing_src_modules_in_text(
    *,
    path: Path,
    text: str,
    module_dir: Path = MODULE_DIR,
) -> list[str]:
    violations: list[str] = []
    for section in _parse_sections(text):
        if section.retired:
            continue
        scan_text = f"{section.title}\n{section.body}"
        for module in sorted(set(SRC_MODULE_RE.findall(scan_text))):
            if "*" in module:
                continue
            if not _resolve_src_module(module, module_dir=module_dir).is_file():
                violations.append(f"{path}: section {section.title!r} cites missing {module}")
    return violations


def _governing_doc_paths() -> list[Path]:
    return [*GOVERNING_ROOTS, *_docs_outside_archive()]


def _extract_pre_retirement_closer_block(old_full: str) -> str:
    start = _RETIRED_CLOSER_HEADING.search(old_full)
    end = _WHERE_PIPELINE_HEADING.search(old_full)
    if not start or not end or end.start() <= start.start():
        pytest.fail("could not locate pre-retirement ARCHITECTURE.md closer opening")
    return old_full[start.start() : end.start()]


def _extract_archived_pre_retirement_closer_block(archived: str) -> str:
    start = _RETIRED_CLOSER_HEADING.search(archived)
    end = _RETIRED_TICK_HEADING.search(archived)
    if not start or not end or end.start() <= start.start():
        pytest.fail("could not locate pre-retirement closer opening in archived history")
    return archived[start.start() : end.start()]


def _live_pre_retirement_closer_block() -> str | None:
    """Live copy of the pre-retirement opening on ``origin/main``, if reachable.

    ``main`` once carried the section in ``ARCHITECTURE.md``; it now archives that
    prose in ``docs/archive/2026-12-24-architecture-history.md``, so check there
    when ``ARCHITECTURE.md`` no longer has the heading.
    """
    result = subprocess.run(
        ["git", "show", "origin/main:ARCHITECTURE.md"],
        text=True,
        cwd=REPO_ROOT,
        capture_output=True,
        timeout=15,
    )
    if result.returncode != 0:
        return None
    if _RETIRED_CLOSER_HEADING.search(result.stdout):
        return _extract_pre_retirement_closer_block(result.stdout)
    archived = subprocess.run(
        ["git", "show", _ARCHIVED_HISTORY_REF],
        text=True,
        cwd=REPO_ROOT,
        capture_output=True,
        timeout=15,
    )
    if archived.returncode != 0:
        return None
    return _extract_archived_pre_retirement_closer_block(archived.stdout)


def _pre_retirement_architecture_opening_block() -> str:
    """Opening prose from ``main`` before #1983 retired the in-tree closer coordinator stack."""
    if not _PRE_RETIREMENT_CLOSER_FIXTURE.is_file():
        pytest.fail(
            f"missing pinned fixture: {_PRE_RETIREMENT_CLOSER_FIXTURE.relative_to(REPO_ROOT)}"
        )
    block = _PRE_RETIREMENT_CLOSER_FIXTURE.read_text(encoding="utf-8")
    live = _live_pre_retirement_closer_block()
    if live is not None:
        assert block.strip() == live.strip(), (
            "tests/fixtures/architecture_pre_retirement_closer_opening.md is stale vs "
            "origin/main; re-extract the #1983 pre-retirement closer section"
        )
    return block


def _architecture_with_pre_retirement_opening(text: str) -> str:
    current_start = _CURRENT_CLOSER_HEADING.search(text)
    current_end = _WHERE_PIPELINE_HEADING.search(text)
    if not current_start or not current_end or current_end.start() <= current_start.start():
        pytest.fail("ARCHITECTURE.md closer opening does not match the expected #1983 layout")
    return (
        text[: current_start.start()]
        + _pre_retirement_architecture_opening_block()
        + text[current_end.start() :]
    )


def test_retired_heading_allows_missing_src_modules_in_body() -> None:
    text = "## Retired feature\n\nSee `src/removed_module.py`.\n"
    problems = _missing_src_modules_in_text(path=Path("example.md"), text=text)
    assert problems == []


def test_heading_inside_fenced_code_block_is_not_a_section() -> None:
    text = (
        "## Current runtime\n\n"
        "```markdown\n"
        "## Retired example\n"
        "```\n\n"
        "Run `src/closer_campaign.py`.\n"
    )
    problems = _missing_src_modules_in_text(path=Path("example.md"), text=text)
    assert problems == [
        "example.md: section 'Current runtime' cites missing src/closer_campaign.py"
    ]


def test_heading_inside_indented_fenced_code_block_is_not_a_section() -> None:
    text = (
        "## Current runtime\n\n"
        "   ```markdown\n"
        "## Retired example\n"
        "   ```\n\n"
        "Run `src/closer_campaign.py`.\n"
    )
    problems = _missing_src_modules_in_text(path=Path("example.md"), text=text)
    assert problems == [
        "example.md: section 'Current runtime' cites missing src/closer_campaign.py"
    ]


def test_active_heading_title_cites_missing_src_module() -> None:
    text = "## Current runtime: src/closer_campaign.py\n\nNo body references.\n"
    problems = _missing_src_modules_in_text(path=Path("example.md"), text=text)
    assert problems == [
        "example.md: section 'Current runtime: src/closer_campaign.py' cites missing src/closer_campaign.py"
    ]


def test_retired_heading_title_with_missing_module_stays_exempt() -> None:
    text = "## Retired runtime: src/closer_campaign.py\n\nNo body references.\n"
    problems = _missing_src_modules_in_text(path=Path("example.md"), text=text)
    assert problems == []


def test_sibling_heading_after_retired_section_is_not_exempt() -> None:
    text = (
        "## Retired feature\n\nSee `src/removed_old.py`.\n\n"
        "## Active feature\n\nSee `src/removed_new.py`.\n"
    )
    problems = _missing_src_modules_in_text(path=Path("example.md"), text=text)
    assert problems == ["example.md: section 'Active feature' cites missing src/removed_new.py"]


def test_resolves_src_modules_in_flat_exec_mirror_layout(tmp_path: Path) -> None:
    (tmp_path / "verify.py").write_text("# flat mirror module\n", encoding="utf-8")
    text = "## Current\n\nRun `src/verify.py` and `src/deleted_mod.py`.\n"
    problems = _missing_src_modules_in_text(
        path=Path("example.md"),
        text=text,
        module_dir=tmp_path,
    )
    assert problems == ["example.md: section 'Current' cites missing src/deleted_mod.py"]


def test_architecture_pre_retirement_opening_cites_removed_src_modules() -> None:
    """Deliberate break: restoring main's closer opening must fail the governing-docs guard."""
    relative = Path("ARCHITECTURE.md")
    text = (REPO_ROOT / relative).read_text(encoding="utf-8")
    broken = _architecture_with_pre_retirement_opening(text)
    problems = _missing_src_modules_in_text(path=relative, text=broken)
    assert problems, "pre-retirement opening must cite at least one removed src/*.py module"
    assert any("closer_campaign.py" in row for row in problems)
    # Same assertion path as test_governing_docs_do_not_present_deleted_modules_as_current.
    with pytest.raises(AssertionError, match="missing src modules presented as current"):
        assert not problems, "missing src modules presented as current:\n" + "\n".join(problems)


def test_governing_docs_do_not_present_deleted_modules_as_current() -> None:
    """ARCHITECTURE, ORCHESTRATOR, and active docs must not name absent src modules as live code."""
    problems: list[str] = []
    for path in _governing_doc_paths():
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        problems.extend(_missing_src_modules_in_text(path=path.relative_to(REPO_ROOT), text=text))
    assert not problems, "missing src modules presented as current:\n" + "\n".join(problems)
