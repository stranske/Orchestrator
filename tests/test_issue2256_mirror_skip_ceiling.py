"""Issue #2256: PR #2062's root-report guard must not charge an extra git-family skip in the exec mirror.

Advisory panel (gemini) reported `mirror_skipped_max` 22 > 21 after `test_no_generated_reports_in_the
root` called `require_git()` and pytest-skipped in the flat copy. `verify.py` enforces the ceiling
through `_ceiling_problems` / `_ceiling_report` with shape `exec mirror` and key `mirror_skipped_max`
(see verify.py selftest and `scripts/verify_before_sync.sh`, which runs `verify.py` on the tree built
by `scripts/build_exec_mirror.sh`).
"""

from __future__ import annotations

from pathlib import Path

import verify

ROOT_GUARD = Path(__file__).resolve().parent / "test_root_is_clean.py"


def test_mirror_skipped_max_ceiling_is_twenty_one_for_exec_mirror_shape():
    floor = {"mirror_skipped_max": 21}
    at_limit = {key: 0 for key, _ in verify.CEILINGS}
    at_limit["skipped_max"] = 21
    problems = verify._ceiling_problems(floor, at_limit, shape=verify.EXEC_MIRROR)
    assert problems == []

    one_over = {**at_limit, "skipped_max": 22}
    over = verify._ceiling_problems(floor, one_over, shape=verify.EXEC_MIRROR)
    assert len(over) == 1
    assert "`mirror_skipped_max`" in over[0]
    assert "22/21" in over[0] or "22 skipped" in over[0]


def test_root_report_guard_does_not_call_require_git():
    """PR #2062's skip came from `require_git()` at the top of the mirror-facing test."""
    text = ROOT_GUARD.read_text(encoding="utf-8")
    assert "def require_git" not in text
    assert "    require_git()" not in text
    assert "_root_report_offenders" in text
