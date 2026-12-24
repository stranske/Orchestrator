"""README operational limits must cite the same defaults as orchestrate.sh and backlog.py."""

from __future__ import annotations

import re

import pytest

import backlog
import paths

_ORCH_SHADOW_DEFAULT_RE = re.compile(
    r'export ORCH_RUNTIME_AC_SHADOW_BUDGET="\$\{ORCH_RUNTIME_AC_SHADOW_BUDGET:-(\d+)\}"'
)
_README_SHADOW_DEFAULT_RE = re.compile(
    r"`ORCH_RUNTIME_AC_SHADOW_BUDGET`\s*\(default\s+`(\d+)`\s+in\s+`orchestrate\.sh`\)"
)
_SUPPORTED_REPOS_POINTER_RE = re.compile(
    r"`SUPPORTED_REPOS`\s*\(`src/backlog\.py`\)",
)
_NUMERIC_SUPPORTED_REPOS_RE = re.compile(r"\b(\d+)\s+supported\s+repos\b", re.I)
_NUMERIC_GITHUB_REPOS_RE = re.compile(r"\b(\d+)\s+GitHub\s+repos\b", re.I)
_TILDE_GITHUB_REPOS_RE = re.compile(r"~\s*(\d+)\s+GitHub\s+repos", re.I)
_COUNT_WORDS = (
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
    "twenty",
)
_WORD_SUPPORTED_REPOS_RE = re.compile(
    r"\b(" + "|".join(_COUNT_WORDS) + r")\s+supported\s+repos\b",
    re.I,
)
_WORD_GITHUB_REPOS_RE = re.compile(
    r"\b(" + "|".join(_COUNT_WORDS) + r")\s+GitHub\s+repos\b",
    re.I,
)
_NUMERIC_SUPPORTED_REPOSITORIES_RE = re.compile(r"\b(\d+)\s+supported\s+repositories\b", re.I)
_WORD_SUPPORTED_REPOSITORIES_RE = re.compile(
    r"\b(" + "|".join(_COUNT_WORDS) + r")\s+supported\s+repositories\b",
    re.I,
)
_TILDE_SUPPORTED_REPOS_RE = re.compile(r"~\s*(\d+)\s+supported\s+repos\b", re.I)
_WORD_TO_COUNT = {
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
}


def _shadow_budget_default_from_orchestrate(text: str) -> str:
    match = _ORCH_SHADOW_DEFAULT_RE.search(text)
    assert match, (
        "orchestrate.sh must export ORCH_RUNTIME_AC_SHADOW_BUDGET with a :- default; "
        "found no match"
    )
    return match.group(1)


def _claimed_supported_repo_counts(text: str) -> list[int]:
    claims: list[int] = []
    claims.extend(int(m.group(1)) for m in _NUMERIC_SUPPORTED_REPOS_RE.finditer(text))
    claims.extend(int(m.group(1)) for m in _NUMERIC_GITHUB_REPOS_RE.finditer(text))
    claims.extend(int(m.group(1)) for m in _TILDE_GITHUB_REPOS_RE.finditer(text))
    claims.extend(int(m.group(1)) for m in _NUMERIC_SUPPORTED_REPOSITORIES_RE.finditer(text))
    claims.extend(int(m.group(1)) for m in _TILDE_SUPPORTED_REPOS_RE.finditer(text))
    for pattern in (
        _WORD_SUPPORTED_REPOS_RE,
        _WORD_GITHUB_REPOS_RE,
        _WORD_SUPPORTED_REPOSITORIES_RE,
    ):
        for match in pattern.finditer(text):
            claims.append(_WORD_TO_COUNT[match.group(1).lower()])
    return claims


def _readme_shadow_citation(readme: str, orchestrate: str) -> str:
    shadow_default = _shadow_budget_default_from_orchestrate(orchestrate)
    return f"`ORCH_RUNTIME_AC_SHADOW_BUDGET` (default `{shadow_default}` in `orchestrate.sh`)"


def _assert_readme_limits_match(readme: str, orchestrate: str) -> None:
    shadow_default = _shadow_budget_default_from_orchestrate(orchestrate)

    assert (
        "ORCH_RUNTIME_AC_SHADOW_BUDGET" in readme
    ), "README.md must name ORCH_RUNTIME_AC_SHADOW_BUDGET for the runtime-AC shadow bound"
    assert "MAX_RUNTIME_AC_SHADOW_EXECUTIONS" not in readme, (
        "README.md must not cite obsolete MAX_RUNTIME_AC_SHADOW_EXECUTIONS; "
        "use ORCH_RUNTIME_AC_SHADOW_BUDGET (see orchestrate.sh)"
    )
    readme_shadow = _README_SHADOW_DEFAULT_RE.search(readme)
    assert readme_shadow, (
        "README.md must cite ORCH_RUNTIME_AC_SHADOW_BUDGET with "
        "(default `N` in `orchestrate.sh`) beside the env name"
    )
    assert readme_shadow.group(1) == shadow_default, (
        f"README.md states shadow budget default {readme_shadow.group(1)!r} but "
        f"orchestrate.sh default is {shadow_default!r}"
    )

    pointers = list(_SUPPORTED_REPOS_POINTER_RE.finditer(readme))
    assert len(pointers) >= 2, (
        "README.md must point fleet scope at `SUPPORTED_REPOS` (`src/backlog.py`) "
        "at both fleet-scope sites (introduction and opener triage shadow) "
        "instead of hard-coded repo counts"
    )

    fleet_size = len(backlog.SUPPORTED_REPOS)
    mismatched = [n for n in _claimed_supported_repo_counts(readme) if n != fleet_size]
    assert not mismatched, (
        f"README.md claims supported-repo counts {mismatched} but "
        f"SUPPORTED_REPOS has {fleet_size} entries in src/backlog.py"
    )


_PLANNING_ARCHIVE = paths.REPO_ROOT / "docs/archive/2026-12-24-planning-history.md"


def test_planning_archive_gemini_model_cites_model_table():
    """Retired PLANNING milestones live in the archive; Gemini defaults cite model_table.py."""
    text = _PLANNING_ARCHIVE.read_text(encoding="utf-8")
    assert "ORCH_GEMINI_MODEL" in text
    lines = text.splitlines()
    model_lines = [i for i, line in enumerate(lines) if "gemini-2.5-pro" in line]
    assert model_lines, "archive must keep the ship-time Gemini model name for context"
    for index in model_lines:
        assert "historical" in lines[index].lower(), (
            "the ship-time Gemini model must be marked historical on its own line, "
            "not presented as the current default"
        )
        nearby = "\n".join(lines[max(0, index - 3) : index + 4])
        assert "`src/model_table.py`" in nearby, (
            "the historical Gemini model note must point at `src/model_table.py` nearby"
        )


def test_readme_limits_match_the_code():
    readme = (paths.REPO_ROOT / "README.md").read_text(encoding="utf-8")
    orchestrate = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    _assert_readme_limits_match(readme, orchestrate)


def test_readme_limits_deliberate_break_obsolete_shadow_env():
    """Pre-#1988 README cited MAX_RUNTIME_AC_SHADOW_EXECUTIONS=3; named test must fail."""
    readme = (paths.REPO_ROOT / "README.md").read_text(encoding="utf-8")
    orchestrate = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    citation = _readme_shadow_citation(readme, orchestrate)
    assert citation in readme
    broken = readme.replace(citation, "`MAX_RUNTIME_AC_SHADOW_EXECUTIONS=3`", 1)
    with pytest.raises(AssertionError, match="ORCH_RUNTIME_AC_SHADOW_BUDGET"):
        _assert_readme_limits_match(broken, orchestrate)


def test_readme_limits_deliberate_break_wrong_repo_count():
    """A repo count that differs from SUPPORTED_REPOS must fail the named test."""
    readme = (paths.REPO_ROOT / "README.md").read_text(encoding="utf-8")
    orchestrate = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    wrong = len(backlog.SUPPORTED_REPOS) + 1
    broken = f"{readme}\n\n{wrong} supported repos\n"
    with pytest.raises(AssertionError, match="SUPPORTED_REPOS has"):
        _assert_readme_limits_match(broken, orchestrate)


def test_readme_limits_deliberate_break_wrong_github_repo_count():
    """A plain (non-tilde) GitHub repo count that differs must fail the named test."""
    readme = (paths.REPO_ROOT / "README.md").read_text(encoding="utf-8")
    orchestrate = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    wrong = len(backlog.SUPPORTED_REPOS) + 1
    broken = f"{readme}\n\n{wrong} GitHub repos\n"
    with pytest.raises(AssertionError, match="SUPPORTED_REPOS has"):
        _assert_readme_limits_match(broken, orchestrate)


def test_readme_limits_deliberate_break_word_github_repo_count():
    """A spelled-out GitHub repo count that differs must fail the named test."""
    readme = (paths.REPO_ROOT / "README.md").read_text(encoding="utf-8")
    orchestrate = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    wrong_word = next(
        word for word, count in _WORD_TO_COUNT.items() if count != len(backlog.SUPPORTED_REPOS)
    )
    broken = f"{readme}\n\n{wrong_word} GitHub repos\n"
    with pytest.raises(AssertionError, match="SUPPORTED_REPOS has"):
        _assert_readme_limits_match(broken, orchestrate)


def test_readme_limits_deliberate_break_supported_repositories_count():
    """The long form 'supported repositories' must not smuggle a wrong count past."""
    readme = (paths.REPO_ROOT / "README.md").read_text(encoding="utf-8")
    orchestrate = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    wrong = len(backlog.SUPPORTED_REPOS) + 1
    broken = f"{readme}\n\n{wrong} supported repositories\n"
    with pytest.raises(AssertionError, match="SUPPORTED_REPOS has"):
        _assert_readme_limits_match(broken, orchestrate)


def test_readme_limits_deliberate_break_wrong_shadow_default():
    """Pre-#1988 limit 3 disagrees with orchestrate.sh ORCH_RUNTIME_AC_SHADOW_BUDGET default."""
    readme = (paths.REPO_ROOT / "README.md").read_text(encoding="utf-8")
    orchestrate = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    citation = _readme_shadow_citation(readme, orchestrate)
    broken = readme.replace(
        citation,
        "`ORCH_RUNTIME_AC_SHADOW_BUDGET` (default `3` in `orchestrate.sh`)",
        1,
    )
    with pytest.raises(AssertionError, match="orchestrate.sh default"):
        _assert_readme_limits_match(broken, orchestrate)
