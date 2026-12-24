"""Verify required-reading docs stay current and hold no retired/history sections.

Issue #1990: AGENTS.md and CLAUDE.md require reading six root documents before starting work.
Dated history and retired-component notes belong in dated files under `docs/archive/`, leaving
only the current design and a single one-line link in `ARCHITECTURE.md` and `PLANNING.md`.
"""

from __future__ import annotations

import re
from pathlib import Path

import paths

ROOT = paths.REPO_ROOT

REQUIRED_READING_FILES: tuple[str, ...] = (
    "AGENTS.md",
    "CLAUDE.md",
    "ORCHESTRATOR.md",
    "ARCHITECTURE.md",
    "PLANNING.md",
    "README.md",
)

ARCHIVE_LINK_RE = re.compile(r"docs/archive/(\d{4}-\d{2}-\d{2}-[A-Za-z0-9._-]+\.md)")

# Headings that mark a section as retired, archived, or pre-cron historical record.
RETIRED_OR_HISTORY_HEADING_RE = re.compile(
    r"(?i)\b(?:retired|history|historical|archived?|superseded|before\s+cron-live)\b"
)

# Section-body callouts or declarations marking a block as retired or historical prose.
RETIRED_OR_HISTORY_BODY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("retired callout", re.compile(r"(?m)^>\s*\*\*Retired\b")),
    ("dated retired block", re.compile(r"(?m)^\*\*Retired\s+\d{4}-\d{2}-\d{2}\b")),
    (
        "bold retired-design header",
        re.compile(
            r"(?im)^\*\*[^*\n]*(?:\b(?:is|are|was|were)\s+retired\b|;\s*retired\b)[^*\n]*\*\*"
        ),
    ),
    ("history-below marker", re.compile(r"(?i)\bthe\s+text\s+below\s+is\s+history\b")),
    ("historical-prose-above marker", re.compile(r"(?i)\bhistorical\s+prose\s+above\b")),
    (
        "retired-design marker",
        re.compile(r"(?i)\bdescribes?\s+the\s+retired\s+design\b"),
    ),
)


def _iter_sections(text: str) -> list[tuple[int, str, str]]:
    """Split a Markdown document into (start_line, heading, body) sections outside code fences."""
    sections: list[tuple[int, str, list[str]]] = [(1, "(preamble)", [])]
    in_fence = False
    for lineno, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            sections[-1][2].append(line)
            continue
        if not in_fence and re.match(r"^#{1,6}\s+", line):
            sections.append((lineno, line.strip(), []))
        else:
            sections[-1][2].append(line)
    return [(start, heading, "\n".join(body)) for start, heading, body in sections]


def _strip_archive_pointer_lines(text: str) -> tuple[str, list[tuple[int, str]]]:
    """Remove single-line `docs/archive/` pointers and return them separately."""
    kept: list[str] = []
    pointers: list[tuple[int, str]] = []
    for idx, line in enumerate(text.splitlines(), 1):
        if "docs/archive/" in line:
            pointers.append((idx, line))
        else:
            kept.append(line)
    return "\n".join(kept), pointers


def _check_no_history_sections(doc_path: Path) -> list[str]:
    """Return human-readable violations for retired/history sections in `doc_path`."""
    text = doc_path.read_text(encoding="utf-8")
    violations: list[str] = []

    archive_lines = [
        (lineno, line)
        for lineno, line in enumerate(text.splitlines(), 1)
        if "docs/archive/" in line
    ]
    if len(archive_lines) != 1:
        violations.append(
            f"{doc_path.name}: expected exactly one one-line link to docs/archive/, "
            f"found {len(archive_lines)}"
        )
    else:
        lineno, line = archive_lines[0]
        match = ARCHIVE_LINK_RE.search(line)
        if not match:
            violations.append(
                f"{doc_path.name}:{lineno}: docs/archive/ link must name a dated file "
                f"(YYYY-MM-DD-*.md): {line!r}"
            )
        else:
            target = ROOT / "docs" / "archive" / match.group(1)
            if not target.is_file():
                violations.append(
                    f"{doc_path.name}:{lineno}: archive target does not exist: {target}"
                )

    for start_line, heading, body in _iter_sections(text):
        if heading != "(preamble)" and RETIRED_OR_HISTORY_HEADING_RE.search(heading):
            violations.append(
                f"{doc_path.name}:{start_line}: heading marked as retired/history: {heading}"
            )
        filtered_body, _ = _strip_archive_pointer_lines(body)
        # Check body text outside fenced code blocks.
        non_fence_lines: list[str] = []
        in_fence = False
        for line in filtered_body.splitlines():
            if line.lstrip().startswith("```"):
                in_fence = not in_fence
                continue
            if not in_fence:
                non_fence_lines.append(line)
        plain_body = "\n".join(non_fence_lines)
        for label, pattern in RETIRED_OR_HISTORY_BODY_PATTERNS:
            hit = pattern.search(plain_body)
            if hit:
                violations.append(
                    f"{doc_path.name}:{start_line} ({heading}): {label} matched {hit.group(0)!r}"
                )

    return violations


def test_required_files_hold_no_history_sections() -> None:
    """No section of ARCHITECTURE.md or PLANNING.md may be marked as retired or as history
    outside a one-line link to docs/archive/. Prints the total line count of the required files
    without enforcing a line-count cap."""
    counts: dict[str, int] = {}
    for name in REQUIRED_READING_FILES:
        path = ROOT / name
        assert path.is_file(), f"missing required-reading file: {name}"
        counts[name] = len(path.read_text(encoding="utf-8").splitlines())

    total_lines = sum(counts.values())
    breakdown = ", ".join(f"{name}={count}" for name, count in counts.items())
    print(f"required_reading_total_lines={total_lines} ({breakdown})")

    violations: list[str] = []
    for name in ("ARCHITECTURE.md", "PLANNING.md"):
        violations.extend(_check_no_history_sections(ROOT / name))

    assert not violations, "retired/history sections remain in required reading:\n" + "\n".join(
        f"  - {v}" for v in violations
    )


def test_readme_tick_section_points_to_orchestrate_and_cadence_registry() -> None:
    """README.md points to orchestrate.sh and src/cadence_registry.py instead of duplicating
    the numbered tick step list."""
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    match = re.search(
        r"^### The tick \(hourly `orchestrate\.sh --active`\)\n(.*?)(?=^### |\Z)",
        text,
        re.M | re.S,
    )
    assert match, "README.md is missing the `### The tick` section"
    section = match.group(1)
    assert "orchestrate.sh" in section
    assert "src/cadence_registry.py" in section
    assert not re.search(r"(?m)^\d+\.\s+\*\*capacity\.py\*\*", section)
    assert not re.search(r"(?m)^\d+\.\s+\*\*evidence_acquisition\.py\*\*", section)


def test_non_clone_files_are_marked_owner_machine_only() -> None:
    """Key machine-local / gitignored files named in CLAUDE.md and ORCHESTRATOR.md are
    explicitly marked as available only on the owner's machine."""
    checks: tuple[tuple[str, str], ...] = (
        ("CLAUDE.md", "Audits/closer-lane-2026-11/design/lane-design.html"),
        ("CLAUDE.md", "Code/Audits/Orchestrator/2026-07-08-dormancy-rescan.md"),
        ("CLAUDE.md", "LOCAL_POLICY.md"),
        ("ORCHESTRATOR.md", "data/feedback-snapshot.json"),
        ("ORCHESTRATOR.md", "experiments/repo_knowledge.json"),
        ("ORCHESTRATOR.md", "experiments/features.json"),
    )
    for filename, needle in checks:
        text = (ROOT / filename).read_text(encoding="utf-8")
        idx = text.find(needle)
        assert idx != -1, f"{needle!r} not found in {filename}"
        window = text[max(0, idx - 220) : idx + len(needle) + 220].lower()
        assert "owner's machine" in window, (
            f"{filename} names {needle!r} without marking it as available only on the "
            "owner's machine"
        )
