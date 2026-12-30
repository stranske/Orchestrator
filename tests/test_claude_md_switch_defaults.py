"""Verify CLAUDE.md §4 only names ORCH_* switches whose default in orchestrate.sh is 0.

Issue #1984: CLAUDE.md §4 ("Safety switches") previously listed switches as default-OFF after
orchestrate.sh had turned them ON or retired them. Keep that paragraph honest by reading the
concrete ORCH_* switch names it lists and checking each one's resolved tick default against
orchestrate.sh.
"""

from __future__ import annotations

import re

import pytest

import capability_recurrence_check as recurrence
import paths

CLAUDE_MD = paths.REPO_ROOT / "CLAUDE.md"
_SAFETY_SWITCHES_HEADING_RE = re.compile(r"(?m)^##\s+4\.\s+Safety switches\s*$")
_ORCH_SWITCH_RE = re.compile(r"\bORCH_[A-Z0-9_]+\b")


@pytest.fixture(autouse=True)
def _fresh_tick_env_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recurrence, "_TICK_ENV", None)
    monkeypatch.setattr(recurrence, "_TICK_ENV_DIAG", None)


def _safety_switches_paragraph(claude_md_text: str) -> str:
    """Return the first paragraph under `## 4. Safety switches` in CLAUDE.md."""
    match = _SAFETY_SWITCHES_HEADING_RE.search(claude_md_text)
    assert match is not None, "CLAUDE.md is missing the `## 4. Safety switches` section"
    after_heading = claude_md_text[match.end() :].splitlines()
    lines: list[str] = []
    for line in after_heading:
        stripped = line.strip()
        if not stripped:
            if lines:
                break
            continue
        if stripped.startswith("#"):
            break
        lines.append(line)
    paragraph = "\n".join(lines).strip()
    assert paragraph, "CLAUDE.md `## 4. Safety switches` has no opening paragraph"
    return paragraph


def _named_orch_switches(paragraph: str) -> list[str]:
    """Extract unique concrete `ORCH_*` switch names in order of appearance."""
    seen: set[str] = set()
    names: list[str] = []
    for name in _ORCH_SWITCH_RE.findall(paragraph):
        if name not in seen:
            seen.add(name)
            names.append(name)
    return names


def _resolve_orchestrate_defaults(
    flags: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, tuple[str | None, str]]:
    """Evaluate orchestrate.sh defaults for `flags` without ambient overrides."""
    for flag in flags:
        monkeypatch.delenv(flag, raising=False)
    monkeypatch.setattr(recurrence, "_TICK_ENV", None)
    monkeypatch.setattr(recurrence, "_TICK_ENV_DIAG", None)
    status = recurrence.tick_env_status(refresh=True, log=False)
    assert (
        status.get("outcome") == "ok"
    ), f"orchestrate.sh prologue did not evaluate cleanly: {recurrence.tick_env_failure_message(status)}"
    return {flag: recurrence.as_the_tick_sees_it(flag) for flag in flags}


def _assert_default_off_paragraph(
    paragraph: str,
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    """Assert `paragraph` points to orchestrate.sh and every named ORCH_* defaults to 0."""
    assert (
        "orchestrate.sh" in paragraph
    ), "CLAUDE.md §4 opening paragraph must point to orchestrate.sh as the source for other switches"
    flags = _named_orch_switches(paragraph)
    assert (
        flags
    ), "CLAUDE.md §4 opening paragraph must name at least one concrete default-OFF ORCH_* switch"
    resolved = _resolve_orchestrate_defaults(flags, monkeypatch)
    offenders = [
        f"{flag}={value!r} (source={source!r})"
        for flag, (value, source) in resolved.items()
        if value != "0" or source != "tick"
    ]
    assert not offenders, (
        "CLAUDE.md §4 lists switch(es) as default-OFF whose default in orchestrate.sh is not 0: "
        + ", ".join(offenders)
    )
    return flags


def test_switches_called_default_off_are_off_in_orchestrate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every concrete ORCH_* switch named in CLAUDE.md §4 defaults to 0 in orchestrate.sh."""
    paragraph = _safety_switches_paragraph(CLAUDE_MD.read_text(encoding="utf-8"))
    _assert_default_off_paragraph(paragraph, monkeypatch)


def test_on_by_default_switch_in_paragraph_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Naming an on-by-default switch (ORCH_RUN_ADVERSARIAL_REVIEW) in the paragraph fails the guard."""
    paragraph = _safety_switches_paragraph(CLAUDE_MD.read_text(encoding="utf-8"))
    broken = paragraph + " Also `ORCH_RUN_ADVERSARIAL_REVIEW`."
    with pytest.raises(AssertionError, match="ORCH_RUN_ADVERSARIAL_REVIEW"):
        _assert_default_off_paragraph(broken, monkeypatch)


def test_unknown_switch_in_paragraph_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Naming a switch not exported as 0 by orchestrate.sh fails the guard."""
    paragraph = (
        "Default-OFF `ORCH_*` flags include `ORCH_NONEXISTENT_SWITCH`; see `orchestrate.sh`."
    )
    with pytest.raises(AssertionError, match="ORCH_NONEXISTENT_SWITCH"):
        _assert_default_off_paragraph(paragraph, monkeypatch)


def test_ambient_env_overrides_do_not_mask_orchestrate_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambient ORCH_* env vars must neither hide an ON default nor break an OFF default."""
    monkeypatch.setenv("ORCH_DISPATCH_LANE", "1")
    monkeypatch.setenv("ORCH_RESEARCH_ARM", "1")
    monkeypatch.setenv("ORCH_RUN_ADVERSARIAL_REVIEW", "0")
    paragraph = _safety_switches_paragraph(CLAUDE_MD.read_text(encoding="utf-8"))
    _assert_default_off_paragraph(paragraph, monkeypatch)
    with pytest.raises(AssertionError, match="ORCH_RUN_ADVERSARIAL_REVIEW"):
        _assert_default_off_paragraph(paragraph + " `ORCH_RUN_ADVERSARIAL_REVIEW`.", monkeypatch)
