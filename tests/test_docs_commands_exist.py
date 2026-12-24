"""Guard against stale src/*.py and tests/*.py command paths in key docs."""

from __future__ import annotations

import re
from pathlib import Path

import paths

TARGET_DOCS = (
    "docs/TRANSPORT_QUALIFICATION.md",
    "docs/NON_CLAUDE_DATA_ONLY_BOUNDARIES.md",
    "docs/CI_SHARDING.md",
)

PYTHON_PATH_RE = re.compile(r"(?<![A-Za-z0-9_./-])((?:src|tests)/[A-Za-z0-9_./-]+\.py)\b")


def _extract_python_paths(text: str) -> list[str]:
    return sorted(set(PYTHON_PATH_RE.findall(text)))


def _resolve_doc_python_path(rel_path: str) -> Path:
    """Resolve src/*.py and tests/*.py in both checkout and flat exec-mirror layouts."""
    if rel_path.startswith("src/"):
        return paths.MODULE_DIR / rel_path.removeprefix("src/")
    if rel_path.startswith("tests/"):
        return paths.TESTS_DIR / rel_path.removeprefix("tests/")
    return paths.REPO_ROOT / rel_path


def test_python_paths_in_these_docs_exist() -> None:
    missing: list[str] = []
    for doc_rel in TARGET_DOCS:
        doc_path = paths.REPO_ROOT / doc_rel
        assert doc_path.is_file(), f"documented file missing: {doc_rel}"
        extracted = _extract_python_paths(doc_path.read_text(encoding="utf-8"))
        assert extracted, f"no src/*.py or tests/*.py paths extracted from {doc_rel}"
        for rel_path in extracted:
            resolved = _resolve_doc_python_path(rel_path)
            if not resolved.is_file():
                missing.append(f"{doc_rel}: {rel_path} (resolved to {resolved})")
    assert not missing, "missing Python paths referenced in docs:\n" + "\n".join(missing)
