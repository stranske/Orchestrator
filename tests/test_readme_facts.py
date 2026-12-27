"""README operational limits must cite the same defaults as orchestrate.sh and backlog.py."""

from __future__ import annotations

import re

import pytest

import backlog
import paths

_ORCH_SHADOW_DEFAULT_RE = re.compile(
    r'export ORCH_RUNTIME_AC_SHADOW_BUDGET="\$\{ORCH_RUNTIME_AC_SHADOW_BUDGET:-(\d+)\}"',
)
_README_SHADOW_DEFAULT_RE = re.compile(
    r"`ORCH_RUNTIME_AC_SHADOW_BUDGET`\s*\(default\s+`(\d+)`\s+in\s+`orchestrate\.sh`\)",
)
_SUPPORTED_REPOS_POINTER_RE = re.compile(r"`SUPPORTED_REPOS`\s*\(`src/backlog\.py`\)")
_COUNT_WORDS = (
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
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
    "twenty-one",
)
_COUNT_TOKEN = r"(\d+|" + "|".join(_COUNT_WORDS) + r")"
_COUNT_WRAPPED = r"(?:`)?" + _COUNT_TOKEN + r"(?:`)?"
# One claim shape covers every ordering the fleet-scope sentences have used:
# an optional tilde, a numeric or spelled-out count, then any combination of
# "supported" / "GitHub" before "repos"/"repositories" (including neither, so
# a bare "19 repos" or "19 supported GitHub repos" cannot slip past).
_CLAIMED_REPO_COUNT_RE = re.compile(
    r"~?\s*\b" + _COUNT_WRAPPED + r"\s+(?:supported\s+)?(?:GitHub\s+)?(?:repos|repositories)\b",
    re.I,
)
_HYPHEN_REPO_COUNT_RE = re.compile(
    r"\b" + _COUNT_WRAPPED + r"-repos?\s+fleet\b",
    re.I,
)
_WORD_TO_COUNT = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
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
    "twenty-one": 21,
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
    for match in _CLAIMED_REPO_COUNT_RE.finditer(text):
        token = match.group(1).lower()
        claims.append(int(token) if token.isdigit() else _WORD_TO_COUNT[token])
    for match in _HYPHEN_REPO_COUNT_RE.finditer(text):
        token = match.group(1).lower()
        claims.append(int(token) if token.isdigit() else _WORD_TO_COUNT[token])
    return claims


def _wrong_low_count_word() -> str:
    """First spelled-out count below ten that differs from the fleet size."""
    fleet_size = len(backlog.SUPPORTED_REPOS)
    return next(
        word for word, count in _WORD_TO_COUNT.items() if count < 10 and count != fleet_size
    )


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
        assert (
            "`src/model_table.py`" in nearby
        ), "the historical Gemini model note must point at `src/model_table.py` nearby"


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


def test_readme_limits_deliberate_break_obsolete_shadow_env_coexists():
    """Valid citation plus obsolete env name must fail on the obsolete check, not shadow name."""
    readme = (paths.REPO_ROOT / "README.md").read_text(encoding="utf-8")
    orchestrate = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    citation = _readme_shadow_citation(readme, orchestrate)
    assert citation in readme
    broken = f"{readme}\n\nMAX_RUNTIME_AC_SHADOW_EXECUTIONS=3\n"
    with pytest.raises(AssertionError, match="must not cite obsolete"):
        _assert_readme_limits_match(broken, orchestrate)


def test_readme_limits_deliberate_break_wrong_repo_count():
    """A repo count that differs from SUPPORTED_REPOS must fail the named test."""
    readme = (paths.REPO_ROOT / "README.md").read_text(encoding="utf-8")
    orchestrate = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    fleet_size = len(backlog.SUPPORTED_REPOS)
    wrong = fleet_size + 1
    wrong_word = [w for w, c in _WORD_TO_COUNT.items() if c != fleet_size][0]
    variants = (
        f"{wrong} supported repos",
        f"{wrong} supported GitHub repos",
        f"~{wrong} supported GitHub repositories",
        f"{wrong_word} supported GitHub repos",
        f"{wrong} repos",
        f"{wrong}-repo fleet",
    )
    for variant in variants:
        broken = f"{readme}\n\n{variant}\n"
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
    fleet_size = len(backlog.SUPPORTED_REPOS)
    wrong_word = [w for w, c in _WORD_TO_COUNT.items() if c != fleet_size][0]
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


def test_readme_limits_deliberate_break_low_word_repo_count():
    """A spelled-out count below ten that differs must fail the named test."""
    readme = (paths.REPO_ROOT / "README.md").read_text(encoding="utf-8")
    orchestrate = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    wrong_word = _wrong_low_count_word()
    for variant in (f"{wrong_word} supported repos", f"{wrong_word}-repo fleet"):
        broken = f"{readme}\n\n{variant}\n"
        with pytest.raises(AssertionError, match="SUPPORTED_REPOS has"):
            _assert_readme_limits_match(broken, orchestrate)


def test_readme_limits_deliberate_break_nine_and_twenty_one_repo_counts():
    """Spelled-out nine / twenty-one must not bypass fleet-size checks."""
    fleet_size = len(backlog.SUPPORTED_REPOS)
    if fleet_size == 9:
        pytest.skip("nine is the live fleet size")
    readme = (paths.REPO_ROOT / "README.md").read_text(encoding="utf-8")
    orchestrate = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    for variant in ("nine supported repos", "twenty-one supported GitHub repos"):
        broken = f"{readme}\n\n{variant}\n"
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


def test_readme_limits_ignores_workflow_hyphen_phrases():
    """Workflow wording like one-repo-at-a-time must not be treated as a fleet count."""
    readme = (paths.REPO_ROOT / "README.md").read_text(encoding="utf-8")
    orchestrate = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    augmented = f"{readme}\n\nRun one-repo-at-a-time to limit blast radius.\n"
    _assert_readme_limits_match(augmented, orchestrate)


def test_readme_limits_deliberate_break_code_span_repo_counts():
    """Backtick-wrapped counts must still be checked against SUPPORTED_REPOS."""
    readme = (paths.REPO_ROOT / "README.md").read_text(encoding="utf-8")
    orchestrate = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    wrong = len(backlog.SUPPORTED_REPOS) + 1
    for variant in (
        f"`{wrong}` supported repos",
        f"`{wrong}`-repo fleet",
    ):
        broken = f"{readme}\n\n{variant}\n"
        with pytest.raises(AssertionError, match="SUPPORTED_REPOS has"):
            _assert_readme_limits_match(broken, orchestrate)
