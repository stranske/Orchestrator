"""The merge-review seat is offered in a fixed order (owner decision 2026-12-25)."""

import pytest

import adversarial
import router

ROUTE = {"codex", "gemini", "cursor", "muse", "claude", "vibe"}


def _select(available):
    """The router's answer when only `available` agents can be chosen."""

    def select(task, cap, *, only, learned):
        live = sorted(only & available)
        return {"agent": live[0]} if live else None

    return select


@pytest.mark.parametrize(
    ("available", "exclude", "expected"),
    [
        (ROUTE, set(), {"codex"}),
        (ROUTE, {"codex"}, {"gemini", "cursor", "muse"}),
        (ROUTE - {"codex"}, set(), {"gemini", "cursor", "muse"}),
        ({"claude", "vibe", "gemini"}, {"codex"}, {"gemini"}),
        ({"claude", "vibe"}, set(), {"claude"}),
        ({"vibe"}, set(), {"vibe"}),
    ],
)
def test_the_seat_goes_to_codex_then_the_others_then_claude_then_vibe(available, exclude, expected):
    pick = adversarial.choose_reviewer(
        exclude, cap={}, learned={}, select_fn=_select(set(available))
    )
    assert pick["agent"] in expected, pick


def test_a_learned_rank_never_lifts_claude_above_an_earlier_tier():
    learned = {"claude": {"rank": 0}, "gemini": {"rank": 3}, "codex": {"rank": 9}}
    picks, exclude = [], set()
    while pick := adversarial.choose_reviewer(
        exclude, cap={}, learned=learned, select_fn=lambda *a, **k: None
    )["agent"]:
        picks.append(pick)
        exclude.add(pick)
    assert picks[0] == "codex"
    assert picks[-2:] == ["claude", "vibe"]


def test_an_agent_in_no_tier_is_offered_the_open_seat(monkeypatch):
    route = {"agents": [{"agent": "newcomer"}, {"agent": "claude"}]}
    monkeypatch.setitem(router.ROUTE_TABLE, "review", route)
    pick = adversarial.choose_reviewer(
        cap={}, learned={}, select_fn=_select({"newcomer", "claude"})
    )
    assert pick["agent"] == "newcomer"
