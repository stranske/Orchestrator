"""A reviewed switch's tick value must come from the window `tick_env` actually evaluates.

`capability_recurrence_check.tick_env` replays orchestrate.sh only up to `_gh_gate()` (plus the
marked exploration-preview block). On 2026-12-10 ORCH_STRATEGY_EXPERIMENT was exported =1 further
down, in the experiment-producer block, so every tick had it ON while the switch review printed
"value: unset — held off; a decision waiting to be made". Two guards:

* every switch the review maps is exported INSIDE that window (registration-free: it walks
  `switch_review.SWITCH_CAPABILITY`, so a newly mapped switch is covered without editing this file);
* a flag exported only past the window resolves as `tick-unresolved:exported_past_inspection`,
  never as the measured `unset`.
"""

import re

import pytest

import capability_recurrence_check as recurrence
import switch_review


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.setattr(recurrence, "_TICK_ENV", None)
    monkeypatch.setattr(recurrence, "_TICK_ENV_DIAG", None)
    yield


def _exports(lines):
    pat = re.compile(r"^\s*export\s+(ORCH_[A-Z0-9_]+)=")
    return {m.group(1) for ln in lines if (m := pat.match(ln))}


def test_every_reviewed_switch_is_exported_inside_the_evaluated_window():
    lines = recurrence.ORCHESTRATE.read_text(encoding="utf-8").splitlines()
    inspection, problem = recurrence.inspection_lines(lines)
    assert problem is None
    exported = _exports(lines)
    inside = _exports(inspection)
    reviewed = set(switch_review.SWITCH_CAPABILITY)
    outside = sorted((reviewed & exported) - inside)
    assert outside == [], (
        f"{outside} exported by orchestrate.sh only below `_gh_gate()`: the switch review would "
        "call them unresolved (formerly: unset/held off) while every tick sets them. Move the "
        "export above `_gh_gate()`, beside the other switch defaults."
    )
    # The window must actually contain the switch defaults, not pass by being empty.
    assert len(reviewed & inside) >= 4, sorted(reviewed & inside)


def test_the_strategy_switch_resolves_on_as_the_tick_sees_it(monkeypatch):
    monkeypatch.delenv("ORCH_STRATEGY_EXPERIMENT", raising=False)
    value, source = recurrence.as_the_tick_sees_it("ORCH_STRATEGY_EXPERIMENT")
    if recurrence.tick_env_status(log=False).get("outcome") != "ok":
        pytest.skip("prologue did not evaluate on this machine (environment, not the tree)")
    assert (value, source) == ("1", "tick")


def test_export_past_the_window_is_unresolved_never_unset(monkeypatch, tmp_path):
    script = tmp_path / "orchestrate.sh"
    script.write_text(
        "export ORCH_EARLY=1\n" "_gh_gate() { :; }\n" 'export ORCH_LATE="${ORCH_LATE:-1}"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(recurrence, "ORCHESTRATE", script)
    monkeypatch.delenv("ORCH_LATE", raising=False)
    monkeypatch.delenv("ORCH_NEVER", raising=False)
    assert recurrence.exported_past_inspection(script.read_text().splitlines()) == ["ORCH_LATE"]
    assert recurrence.as_the_tick_sees_it("ORCH_EARLY") == ("1", "tick")
    value, source = recurrence.as_the_tick_sees_it("ORCH_LATE")
    assert value is None
    assert source == "tick-unresolved:exported_past_inspection"
    assert recurrence.tick_value_unknown(source)
    # A flag the script never exports is still a measured `unset`.
    assert recurrence.as_the_tick_sees_it("ORCH_NEVER") == (None, "unset")
    # An operator's own value still wins, as `${X:-default}` means it does in a real tick.
    monkeypatch.setenv("ORCH_LATE", "0")
    assert recurrence.as_the_tick_sees_it("ORCH_LATE") == ("0", "ambient")
