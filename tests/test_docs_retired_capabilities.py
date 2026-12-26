"""Operator docs must mark reviewed retirements wherever they still name a capability."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

import capabilities
import paths
from capabilities import DECLARED_RETIREMENTS

REPO_ROOT = paths.REPO_ROOT
LEDGER_PATH = paths.MODULE_DIR / "capabilities.py"

# Set only from the deliberate-break test so the named guard reads patched doc text.
_DOC_TEXT_OVERRIDES: dict[Path, str] | None = None

# Files named in issue #1985 / the operator-doc contract.
OPERATOR_DOCS = (
    REPO_ROOT / "ORCHESTRATOR.md",
    REPO_ROOT / "FEEDBACK_LOOP.md",
    REPO_ROOT / "README.md",
)

HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)
BOLD_SECTION_RE = re.compile(r"(?:^|\n)\*\*([^*]+?)\*\*", re.MULTILINE)
LIST_ITEM_RE = re.compile(r"^(?:[-*+]|\d+[.)])[ \t]+(?:\*\*([^*\n]+)\*\*|([^\n]+))", re.MULTILINE)
RETIREMENT_NOTE_RE = re.compile(
    r"retir",
    re.IGNORECASE,
)
RETIREMENT_DATE_OR_LEDGER_RE = re.compile(
    r"20\d{2}-\d{2}-\d{2}|DECLARED_RETIREMENTS",
)

# Extra phrases that name a retired capability without its ledger id (env flags, module names).
CAPABILITY_DOC_ALIASES: dict[str, tuple[str, ...]] = {
    "thompson-hybrid-routing": (
        r"ORCH_EXPLORATION_MODE=thompson-hybrid",
        r"\bThompson-hybrid\b",
    ),
    "range-lane-rollout": (
        r"range_lane_rollout",
        r"range-lane slot",
        r"ORCH_RANGE_LANE_ROLLOUT",
        r"range-lane assignments",
    ),
    "evidence-acquisition": (
        r"evidence_acquisition",
        r"ORCH_EVIDENCE_ACQUISITION",
    ),
    "redirect-apply-bootstrap": (
        r"redirect_apply",
        r"ORCH_REDIRECT_APPLY_BOOTSTRAP",
    ),
    "role-redirect": (r"\bRedirectAgent\b",),
    "role-decomposer": (r"\bDecomposerAgent\b",),
    "role-prompt": (r"\bPromptAgent\b",),
    "issue-readiness": (r"issue_readiness",),
    "rail-exercise-cadence": (r"rail-exercise-cadence",),
    "feature-reflection-cli": (r"feature-reflection-cli", r"feature_reflection"),
}


@dataclass(frozen=True)
class _Section:
    title: str
    body: str


def _mention_patterns(capability_id: str) -> tuple[str, ...]:
    patterns = (rf"\b{re.escape(capability_id)}\b",)
    return patterns + CAPABILITY_DOC_ALIASES.get(capability_id, ())


def _section_has_retirement_note(body: str) -> bool:
    return bool(
        RETIREMENT_NOTE_RE.search(body) and RETIREMENT_DATE_OR_LEDGER_RE.search(body),
    )


def _subdivide_list_items(section: _Section) -> list[_Section]:
    """Require retirement notes within each top-level list item."""
    matches = list(LIST_ITEM_RE.finditer(section.body))
    if not matches:
        return [section]
    sections: list[_Section] = []
    prefix = section.body[: matches[0].start()]
    if prefix.strip():
        sections.append(_Section(title=section.title, body=prefix))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(section.body)
        sections.append(
            _Section(
                title=(match.group(1) or match.group(2)).strip(),
                body=section.body[match.start() : end],
            ),
        )
    return sections


def _parse_operator_sections(path: Path, text: str) -> list[_Section]:
    heading_re = BOLD_SECTION_RE if path.name == "ORCHESTRATOR.md" else HEADING_RE
    matches = list(heading_re.finditer(text))
    if not matches:
        return _subdivide_list_items(_Section(title="", body=text))
    sections = []
    preamble = text[: matches[0].start()]
    if preamble.strip():
        sections.extend(_subdivide_list_items(_Section(title="", body=preamble)))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        section = _Section(title=match.group(1).strip(), body=text[match.start() : end])
        sections.extend(_subdivide_list_items(section))
    return sections


def _retired_capability_ids() -> list[str]:
    return sorted(key.removeprefix("capability:") for key in DECLARED_RETIREMENTS)


def _violations_for_doc(path: Path, *, text: str | None = None) -> list[str]:
    if text is None:
        text = path.read_text(encoding="utf-8")
    problems: list[str] = []
    rel = path.relative_to(REPO_ROOT)
    for section in _parse_operator_sections(path, text):
        if RETIREMENT_NOTE_RE.search(section.title) and RETIREMENT_DATE_OR_LEDGER_RE.search(
            section.title,
        ):
            continue
        for capability_id in _retired_capability_ids():
            if not any(
                re.search(pattern, section.body, re.IGNORECASE)
                for pattern in _mention_patterns(capability_id)
            ):
                continue
            if _section_has_retirement_note(section.body):
                continue
            label = section.title or "(preamble)"
            problems.append(
                f"{rel}: section {label!r} names retired {capability_id!r} without note"
            )
    return problems


def _operator_doc_violations(*, text_overrides: dict[Path, str] | None = None) -> list[str]:
    text_overrides = text_overrides or {}
    problems: list[str] = []
    for path in OPERATOR_DOCS:
        problems.extend(_violations_for_doc(path, text=text_overrides.get(path)))
    return problems


def _assert_operator_docs_mark_retirements(
    *,
    text_overrides: dict[Path, str] | None = None,
) -> None:
    problems = _operator_doc_violations(text_overrides=text_overrides)
    assert not problems, "undocumented retirements in operator docs:\n" + "\n".join(problems)


def test_retired_capabilities_operator_doc_scope_is_issue_1985_contract() -> None:
    """Guard reads only the three operator docs named in issue #1985."""
    assert OPERATOR_DOCS == (
        REPO_ROOT / "ORCHESTRATOR.md",
        REPO_ROOT / "FEEDBACK_LOOP.md",
        REPO_ROOT / "README.md",
    )
    for path in OPERATOR_DOCS:
        assert path.is_file(), f"missing operator doc: {path.relative_to(REPO_ROOT)}"


def test_retired_capabilities_are_marked_where_documented() -> None:
    """``src/capabilities.py`` ``DECLARED_RETIREMENTS`` rows need a dated note in any section that names them."""
    ledger = Path(capabilities.__file__).resolve()
    assert (
        ledger == LEDGER_PATH.resolve()
    ), "DECLARED_RETIREMENTS must be read from src/capabilities.py"
    assert capabilities.DECLARED_RETIREMENTS is DECLARED_RETIREMENTS
    assert DECLARED_RETIREMENTS, "expected reviewed retirements in src/capabilities.py"
    _assert_operator_docs_mark_retirements(text_overrides=_DOC_TEXT_OVERRIDES)


@pytest.mark.parametrize("name", ["README.md", "FEEDBACK_LOOP.md"])
@pytest.mark.parametrize(
    "preceding_text",
    [
        "`thompson-hybrid-routing` retired on 2026-12-22.",
        "- **Exploration** — `thompson-hybrid-routing` retired on 2026-12-22.",
    ],
)
def test_retirement_note_does_not_cover_a_separate_list_item(
    name: str, preceding_text: str
) -> None:
    path = REPO_ROOT / name
    text = (
        f"## Operations\n\n{preceding_text}\n\n"
        "- **Readiness** — `issue-readiness` runs on every tick.\n"
    )
    assert _violations_for_doc(path, text=text) == [
        f"{name}: section 'Readiness' names retired 'issue-readiness' without note"
    ]


_ORCHESTRATOR_667_RETIREMENT = (
    "prefers least-observed eligible agents. The two-arm live trial ended on 2026-12-22, when the owner\n"
    "retired `thompson-hybrid-routing` in `capabilities.DECLARED_RETIREMENTS`."
)
_ORCHESTRATOR_667_PRE_RETIREMENT = (
    "prefers least-observed eligible agents; set `ORCH_EXPLORATION_MODE=thompson-hybrid` to run the posterior\n"
    "sampling challenger selector for a bounded review."
)


def _orchestrator_667_pre_retirement_text(text: str) -> str:
    """Return doc text with the ORCHESTRATOR.md exploration retirement note reverted (#1985)."""
    return text.replace(_ORCHESTRATOR_667_RETIREMENT, _ORCHESTRATOR_667_PRE_RETIREMENT)


def test_retired_capabilities_named_guard_fails_on_pre_retirement_exploration_text() -> None:
    """Pre-retirement ORCHESTRATOR exploration copy must fail the named retirement guard."""
    path = REPO_ROOT / "ORCHESTRATOR.md"
    broken = _orchestrator_667_pre_retirement_text(path.read_text(encoding="utf-8"))
    with pytest.raises(AssertionError, match="thompson-hybrid-routing"):
        _assert_operator_docs_mark_retirements(text_overrides={path: broken})


def test_retired_capabilities_deliberate_break_orchestrator_667_reverted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deliberate break → revert (#1985): restoring pre-retirement text at ``ORCHESTRATOR.md:667`` fails the guard."""
    path = REPO_ROOT / "ORCHESTRATOR.md"
    text = path.read_text(encoding="utf-8")
    assert _ORCHESTRATOR_667_RETIREMENT in text
    broken = _orchestrator_667_pre_retirement_text(text)
    violations = _violations_for_doc(path, text=broken)
    assert any("thompson-hybrid-routing" in entry for entry in violations)
    monkeypatch.setattr(sys.modules[__name__], "_DOC_TEXT_OVERRIDES", {path: broken})
    with pytest.raises(AssertionError, match="thompson-hybrid-routing"):
        test_retired_capabilities_are_marked_where_documented()
    assert not any(
        "thompson-hybrid-routing" in entry for entry in _violations_for_doc(path, text=text)
    ), "reverted ORCHESTRATOR.md must pass the guard"
