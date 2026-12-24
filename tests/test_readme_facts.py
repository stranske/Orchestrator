"""README operational limits must cite the same defaults as orchestrate.sh and backlog.py."""

from __future__ import annotations

import re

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
_TILDE_GITHUB_REPOS_RE = re.compile(r"~\s*(\d+)\s+GitHub\s+repos", re.I)
_WORD_SUPPORTED_REPOS_RE = re.compile(
    r"\b("
    + "|".join(
        (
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
    )
    + r")\s+supported\s+repos\b",
    re.I,
)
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
    claims.extend(int(m.group(1)) for m in _TILDE_GITHUB_REPOS_RE.finditer(text))
    for match in _WORD_SUPPORTED_REPOS_RE.finditer(text):
        claims.append(_WORD_TO_COUNT[match.group(1).lower()])
    return claims


def test_readme_limits_match_the_code():
    readme = (paths.REPO_ROOT / "README.md").read_text(encoding="utf-8")
    orchestrate = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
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
    assert pointers, (
        "README.md must point fleet scope at `SUPPORTED_REPOS` (`src/backlog.py`) "
        "instead of hard-coded repo counts"
    )

    fleet_size = len(backlog.SUPPORTED_REPOS)
    mismatched = [n for n in _claimed_supported_repo_counts(readme) if n != fleet_size]
    assert not mismatched, (
        f"README.md claims supported-repo counts {mismatched} but "
        f"SUPPORTED_REPOS has {fleet_size} entries in src/backlog.py"
    )
