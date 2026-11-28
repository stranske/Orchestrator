"""M4 restated (owner, 2026-10-17): judgment roles reach the lanes where their demand is.

Measured before this change: the four roles were bound only to the Claude `orchestrate` skill
(13 offers in 30 days) while 13,666 lane offers in 30 days went to ten other capabilities; their
consumers sat behind the tick's dispatch lane (off since 2026-09-03) and the monitor printed
`input_off` for one of them. Each binding below names a lane moment, a command and a pool.
"""

from __future__ import annotations

import capability_advisor as ca
import triage_shadow
import value_chain_monitor as vcm

ROLES = {"role-prompt", "role-triage", "role-redirect", "role-decomposer", "role-adjudicator"}
# Retired 2026-11-28 (owner decisions): the monitor skips their rows, so they name no switch.
RETIRED_ROLES = {"role-redirect", "role-decomposer", "role-prompt"}


def test_each_role_is_bound_to_a_lane_moment_within_the_safe_zone():
    opener = ca.SURFACE_BINDINGS["opener-lane"]
    closer = ca.SURFACE_BINDINGS["closer-lane"]
    uploader = ca.SURFACE_BINDINGS["repo-review-uploader"]
    assert {"role-triage", "role-decomposer"} <= set(opener)
    assert "role-redirect" in closer and "redirect-plan" not in closer
    assert "role-adjudicator" in closer, "the dispute moment was already bound"
    assert set(uploader) == {"role-prompt"}
    for surface in ("opener-lane", "closer-lane"):
        assert 3 <= len(ca.SURFACE_BINDINGS[surface]) <= 7, surface
    # Every lane binding of a role names its moment, its command and its pool.
    assert "triage-ranking.json" in opener["role-triage"] and "--consume" in opener["role-triage"]
    assert "roles.py decompose" in opener["role-decomposer"]
    assert (
        "roles.py redirect" in closer["role-redirect"]
        and "redirect-sweep.json" in closer["role-redirect"]
    )
    assert "roles.py prompt --batch" in uploader["role-prompt"]
    for text in (
        opener["role-triage"],
        opener["role-decomposer"],
        closer["role-redirect"],
        uploader["role-prompt"],
    ):
        assert "Pool:" in text


def test_every_role_consumer_behind_a_switch_is_declared():
    """A role whose consumer runs only inside a switched lane names that switch, so the monitor
    prints input_off instead of not_acted_on when the switch is off; the adjudicator's consumer is
    the closer lane, which has no switch. A retired role's row is never reported, so it names
    neither a switch nor a situation query."""
    for role in ROLES - {"role-adjudicator"} - RETIRED_ROLES:
        assert vcm.INPUT_FLAGS.get(role), role
    assert "role-adjudicator" not in vcm.INPUT_FLAGS
    for role in RETIRED_ROLES:
        assert role not in vcm.INPUT_FLAGS and role not in vcm.SITUATION_QUERIES, role


def test_triage_line_prints_its_pool(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    (tmp_path / "capability-program").mkdir()
    line = triage_shadow.summary_line()
    assert line.startswith("triage shadow:")
    assert f"pool followed 0 of {triage_shadow.FOLLOWED_POOL}" in line
    assert triage_shadow.FOLLOWED_POOL == 30
