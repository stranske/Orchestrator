"""The admission gate's rail-exercise fixtures must track the gate's CURRENT requirements.

Both committed `capability-admission-gate` contracts failed their pass arm on every daily run from
2026-10-14 to 2026-12-06 (53 days). The gate was right: the tenth part (`consumer_acts`, #588)
refuses a declared consumer the tree does not define, and both "valid" fixtures named
`fixture.py:consume` / `fixture.py:main`, which never existed. The fixtures predated the part, so
the exercise read as the gate failing while it was the contract that had gone stale, and the
daily report's "failed 5" reached no one.

This pins the property the contracts depend on, in the suite CI runs: each fixture a pass arm
feeds to `--preflight` is ready to build, and each fixture a break arm feeds it is refused. When a
new requirement lands, this fails in that PR, beside the change that made the fixture stale.
"""

from __future__ import annotations

import json
import pathlib

import pytest

import capability_admission

ROOT = pathlib.Path(__file__).resolve().parent / "rail_exercises" / "capability-admission-gate"

READY = (
    ROOT / "arm-a" / "fixtures" / "capability-admission-valid.json",
    ROOT / "arm-b" / "fixtures" / "admission_spec_ok.json",
)
REFUSED = (
    ROOT / "arm-a" / "fixtures" / "capability-admission-invalid.json",
    ROOT / "arm-b" / "fixtures" / "admission_spec_bad.json",
)


def _spec(path: pathlib.Path) -> dict:
    return json.loads(path.read_text())


@pytest.mark.parametrize("path", READY, ids=lambda p: f"{p.parent.parent.name}/{p.name}")
def test_pass_arm_fixture_is_ready_to_build(path: pathlib.Path) -> None:
    spec = _spec(path)
    # The staleness that broke both contracts: a consumer token the tree does not define.
    resolution = capability_admission.consumer_resolution(spec)
    assert resolution["tokens"], f"{path.name} declares no file:symbol consumer"
    assert (
        resolution["unresolved"] == []
    ), f"{path.name} names a consumer this tree does not define: {resolution['unresolved']}"
    verdict = capability_admission.preflight(spec)
    assert verdict["declarable_missing"] == [], verdict
    assert verdict["ready_to_build"] is True, verdict


@pytest.mark.parametrize("path", REFUSED, ids=lambda p: f"{p.parent.parent.name}/{p.name}")
def test_break_arm_fixture_is_refused(path: pathlib.Path) -> None:
    verdict = capability_admission.preflight(_spec(path))
    assert verdict["ready_to_build"] is False, verdict
    assert verdict["declarable_missing"], verdict


def test_contracts_still_feed_these_fixtures() -> None:
    """A renamed fixture would leave the tests above checking a file no contract reads."""
    for arm, ready, refused in (
        ("arm-a", READY[0], REFUSED[0]),
        ("arm-b", READY[1], REFUSED[1]),
    ):
        text = (ROOT / arm / "contract.json").read_text()
        assert text.count(ready.name) >= 1, (arm, ready.name)
        assert text.count(refused.name) >= 1, (arm, refused.name)
