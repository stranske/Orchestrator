"""A no-change pair review leaves the seeded patch untouched (2026-12-20).

The reviewer used to be told to commit a `review-note.txt` when it had nothing to correct; the
scorer then penalised the pair candidate for the extra file (Workflows#5961: 3.50 against 8.50 for
an otherwise byte-identical patch), so the strategy comparison measured the note, not the review.
"""

from __future__ import annotations

import exp_abcd


def _prompt() -> str:
    return exp_abcd.pair_review_prompt("s1", "claude", "abc123", "SPEC BODY")


def test_no_change_review_is_told_to_add_nothing():
    text = _prompt()
    assert "review-note" not in text
    assert "change nothing" in text
    assert "final message" in text


def test_a_defect_the_reviewer_finds_is_corrected_not_only_reported():
    """Workflows#5985: the reviewer named an unhashable-reference crash, called it "not a spec blocker"
    and left it in; both the judges and the merged fix treated it as a defect."""
    text = _prompt()
    assert "only bounded corrections" not in text
    assert "every real defect" in text and "minor or non-blocking" in text
    assert "Stay inside the specification's scope" in text


def test_the_launcher_stamps_the_instructions_on_the_seed():
    source = open(exp_abcd.__file__, encoding="utf-8").read()
    assert source.count('["instructions"] = PAIR_REVIEW_' + "INSTRUCTIONS") == 1


def test_prompt_carries_the_frozen_inputs():
    text = _prompt()
    assert "Seed=s1; implementer=claude; base=abc123." in text
    assert text.endswith("FROZEN SPECIFICATION:\nSPEC BODY")
    assert "Do not push or open a PR." in text


def test_the_launcher_uses_the_prompt_function():
    source = open(exp_abcd.__file__, encoding="utf-8").read()
    assert source.count("prompt = pair_review_" + "prompt(") == 1
