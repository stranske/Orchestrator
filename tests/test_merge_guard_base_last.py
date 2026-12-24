"""The terminal merge re-reads base freshness after every other last-moment gate."""

from __future__ import annotations

import subprocess

import merge_guard

HEAD = "h" * 40


def _open_meta(target: str) -> dict:
    return {
        "target": target,
        "title": "bounded work",
        "labels": [],
        "state": "OPEN",
        "is_draft": False,
        "closing_issues": ["o/r#1"],
        "head_branch": "cursor/issue-1999",
    }


def test_base_moving_during_the_last_review_check_blocks_the_merge():
    """Base can go stale while the final review checkpoint runs; only a last read blocks."""
    review_passes = 0
    merges: list[list[str]] = []

    def review_loop_fn(*args, **kwargs):
        nonlocal review_passes
        review_passes += 1
        return {"required": False, "eligible": True}

    def freshness_fn(repo, num, head):
        if review_passes < 2:
            return {"state": "fresh", "line": "fresh"}
        return {"state": "stale", "line": "base moved during final review read"}

    out = merge_guard.guarded_merge(
        "o/r#9",
        expected_head=HEAD,
        confirm_merge=True,
        metadata_fn=_open_meta,
        gate_fn=lambda *args, **kwargs: None,
        preflight_fn=lambda target, expected_head: {"blocked": False, "head": expected_head},
        panel_fn=lambda *args, **kwargs: {"status": "disabled"},
        adjudicate_fn=lambda *args, **kwargs: None,
        review_loop_fn=review_loop_fn,
        merge_fn=lambda cmd, **kwargs: merges.append(cmd)
        or subprocess.CompletedProcess(cmd, 0, "merged", ""),
        remote_runs_fn=lambda *args, **kwargs: [],
        spawn_fn=lambda *args, **kwargs: {"status": "disabled"},
        require_fresh_base=True,
        freshness_fn=freshness_fn,
        update_branch_fn=lambda repo, num, head: {"ok": True},
    )
    assert review_passes == 2
    assert out["blocked"] and not merges
    assert out["base_freshness"]["state"] == "fresh"
    assert out["base_freshness_final"]["state"] == "stale"
