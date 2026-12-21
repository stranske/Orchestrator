"""Every offer carries its maturity; `dispatch_ready` keeps its one narrow meaning.

Owner decision 2026-12-20. `dispatch_ready` needs lifecycle state `active`, no row has ever reached
it and no code promotes one, so it was false on every answer. Seven skills and the MCP tool turned
that `false` into "never a thing to run". It now answers only "could the SYSTEM run this itself";
whether a capability is worth running is its value-chain grade, read once per consult from the
weekly review through `capabilities.maturity_of`, the same function the inventory prints with.
"""

from __future__ import annotations

import json
from pathlib import Path

import advisor_hermetic
import pytest

_modules = advisor_hermetic.import_under_temporary_runtime("capabilities", "capability_advisor")
capabilities = _modules["capabilities"]
ca = _modules["capability_advisor"]

SURFACE = "t-maturity"
BINDING = {"cap-works": "delivers", "cap-unmeasured": "chain unmeasured", "cap-new": "not graded"}
TEXT = "xyzzy plugh frobnicate"  # a classification miss: only the bound set is offered


def _ledger(tmp_path: Path) -> Path:
    path = tmp_path / "capabilities.json"
    rows = {}
    for cap_id in BINDING:
        row = capabilities._blank_capability(cap_id)
        row["status"] = "generated"
        rows[cap_id] = row
    capabilities.save(rows, path)
    return path


@pytest.fixture
def bound_surface(monkeypatch):
    monkeypatch.setitem(ca.SURFACE_BINDINGS, SURFACE, dict(BINDING))
    return SURFACE


def _review(state: Path) -> dict:
    state.mkdir(parents=True, exist_ok=True)
    (state / capabilities.MATURITY_ARTIFACT).write_text(
        json.dumps(
            {
                "value_chain": {
                    "generated_at": 1_797_811_200,
                    "rows": [
                        {"capability": "cap-works", "first_break": "works"},
                        {"capability": "cap-unmeasured", "first_break": None},
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    # An explicit clock: the review is a day old, so the staleness rule cannot turn this by date.
    return capabilities.maturity_grades(state, now=1_797_811_200 + 86400)


def test_every_offer_carries_the_reviews_grade(tmp_path, bound_surface):
    maturity = _review(tmp_path / "state")
    got = ca.advise(
        TEXT, surface=bound_surface, record=False, path=_ledger(tmp_path), maturity=maturity
    )
    by_id = {m["capability_id"]: m for m in got["capabilities"]}
    assert set(by_id) == set(BINDING), sorted(by_id)
    assert {cid: m["maturity"] for cid, m in by_id.items()} == {
        "cap-works": "works",
        "cap-unmeasured": "unmeasured",
        "cap-new": "not graded",
    }
    assert got["maturity_source"] == {"generated_at": 1_797_811_200, "reason": None}
    # The narrow meaning is unchanged: no row is `active`, so the system dispatches none of them.
    assert all(m["dispatch_ready"] is False for m in by_id.values()), by_id
    text = ca.format_advice(got)
    assert "cap-works  [maturity works; you run it]" in text, text
    assert "advisory" not in text and "never a thing to run" not in text, text


def test_an_unreadable_review_is_unmeasured_on_every_offer_never_a_grade(tmp_path, bound_surface):
    missing = capabilities.maturity_grades(tmp_path / "no-state")
    assert missing["grades"] is None and missing["reason"], missing
    got = ca.advise(
        TEXT, surface=bound_surface, record=False, path=_ledger(tmp_path), maturity=missing
    )
    assert [m["maturity"] for m in got["capabilities"]] == ["unmeasured"] * len(BINDING)
    assert got["maturity_source"]["generated_at"] is None
    assert got["maturity_source"]["reason"], got["maturity_source"]


def test_the_inventory_and_the_advisor_print_one_function():
    """One function, two callers: the inventory cell and the advice word cannot disagree."""
    maturity = {"grades": {"a": "works", "u": None}, "generated_at": 1, "reason": None}
    report = {
        "path": "fixture",
        "capabilities": {
            "a": {**capabilities._blank_capability("a"), "status": "generated"},
            "u": {**capabilities._blank_capability("u"), "status": "wired"},
            "gone": {**capabilities._blank_capability("gone"), "status": "retired"},
        },
    }
    inventory = capabilities.format_inventory(report, maturity)
    for name, cap in report["capabilities"].items():
        word = capabilities.maturity_of(name, cap, maturity)
        assert f"| {name} | {word} | {cap['status']} |" in inventory, (name, word)
