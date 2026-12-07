"""A ledger hold ends when its completion condition completes; its date is only the stop rule.

`capabilities.renew` held a row for `GATED_TTL_DAYS` and recorded nothing about what the hold waited
for, so the 13 KNOWN_GATES rows renewed on 2026-10-04 all waited for 2027-01-02, rows whose measure
had already completed included. A renewal now carries a completion condition (a probe registered in
`renewal_conditions.PROBES`, the measure it decides, and its source), and `renewal_conditions.settle`
acts on the first read at which the condition completes, whatever the date.

These tests pin that relationship and its voice:

* a condition that completes before the stop date is acted on at the next read (the named test,
  with a deliberate break: date-only holds make it FAIL);
* the stop date reports that the condition never arrived, instead of retiring silently;
* the 13 renewals of 2026-10-04 each get the measure already decided for them, once;
* a refused renewal, a failing measure and a later decision each settle the hold and say so;
* unknown is never a fail, and the drained line is a measured zero.

Every ledger here is a temporary file and every probe a stub: no test reads the live ledger, the
Brain or a program artifact.
"""

from __future__ import annotations

import calendar
import json
from pathlib import Path

import pytest

import capabilities
import renewal_conditions

DAY = 86400
TTL = capabilities.GATED_TTL_DAYS * DAY
# A fixed clock, so no assertion depends on the day the suite runs.
NOW = calendar.timegm((2026, 12, 7, 12, 0, 0))
STUB = "_test_stub"


@pytest.fixture(autouse=True)
def _fixed_clock_and_stub_probe(monkeypatch):
    monkeypatch.setattr(capabilities, "_now", lambda: NOW)
    state = {"state": "waiting", "line": "stub: not yet"}

    def stub(params, *, held_since, now):
        if state["state"] == "raise":
            raise RuntimeError("source unreadable")
        return {"state": state["state"], "line": state["line"]}

    monkeypatch.setitem(renewal_conditions.PROBES, STUB, stub)
    return state


def _condition(**extra) -> dict:
    return {"probe": STUB, "measure": "n >= 20 graded", "source": "test decision", **extra}


def _ledger(tmp_path: Path, **rows: dict) -> Path:
    path = tmp_path / "capabilities.json"
    capabilities.save(rows, path)
    return path


def _plain(cap_id: str, **fields) -> dict:
    row = capabilities._blank_capability(cap_id)
    row.update({"status": "wired", "expiry": NOW + DAY, **fields})
    return row


def _gate(cap_id: str, **fields) -> dict:
    """A KNOWN_GATES row as registration seeds it: a live gate must carry `next_transition`."""
    row = capabilities._blank_capability(cap_id)
    row.update(json.loads(json.dumps(capabilities.KNOWN_GATES[cap_id])))
    row.update({"next_transition": "retired", **fields})
    return row


def _raw(path: Path, cap_id: str) -> dict:
    return capabilities.load(path, create=False)[cap_id]


def _held(path: Path, cap_id: str):
    return capabilities.pending_condition(_raw(path, cap_id))


# ---------------------------------------------------------------------------------------------
# The named test (STEP 3): completed before the stop date -> acted on at the next read.
# ---------------------------------------------------------------------------------------------


def test_a_condition_completed_before_its_stop_date_is_acted_on_at_the_next_read(
    tmp_path, _fixed_clock_and_stub_probe
):
    probe = _fixed_clock_and_stub_probe
    path = _ledger(tmp_path, held=_plain("held"))
    held_at = NOW - 10 * DAY
    capabilities.renew(
        "held",
        reason="hold for the trial",
        evidence_refs=["test#1"],
        path=path,
        timestamp=held_at,
        condition=_condition(),
    )
    stop_rule = held_at + TTL
    assert _held(path, "held")["stop_rule"] == stop_rule

    # Not complete: the read holds it, says so, and writes nothing.
    before = _raw(path, "held")
    waiting = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert waiting["counts"]["waiting"] == 1
    assert waiting["completed_held"] == 0
    assert _raw(path, "held") == before

    # The condition completes on day 20 of a 90-day hold: the NEXT read acts on it.
    probe.update(state="pass", line="stub: 21 of 20 graded")
    read_at = NOW + 10 * DAY
    assert read_at < stop_rule, "the point is acting before the date"
    done = renewal_conditions.settle(now=read_at, path=path, env={}, acting={})
    assert done["completed_held_before"] == 1
    assert done["completed_held"] == 0, done
    assert [(s["capability_id"], s["action"]) for s in done["settled"]] == [("held", "renewed")]
    row = _raw(path, "held")
    assert capabilities.pending_condition(row) is None
    assert row["expiry"] == read_at + TTL, "a pass keeps the row through renew, from the read"
    settled = [e for e in row["event_history"] if e["type"] == capabilities.CONDITION_SETTLED_EVENT]
    assert len(settled) == 1 and settled[0]["reading"] == "stub: 21 of 20 graded"
    line = renewal_conditions.format_line(done)
    assert "completed but still held 0" in line
    assert "settled this read 1 (renewed 1)" in line

    # Settled once: the next read has nothing to do and writes nothing.
    after = _raw(path, "held")
    again = renewal_conditions.settle(now=read_at + DAY, path=path, env={}, acting={})
    assert again["rows"] == [] and again["completed_held"] == 0
    assert _raw(path, "held") == after


def test_the_stop_date_reports_that_the_condition_never_arrived(tmp_path, monkeypatch):
    held_at = NOW - 100 * DAY
    path = _ledger(tmp_path, held=_plain("held", expiry=held_at + DAY))
    capabilities.renew(
        "held",
        reason="hold for the trial",
        evidence_refs=["test#1"],
        path=path,
        timestamp=held_at,
        condition=_condition(),
    )
    stop_rule = held_at + TTL
    assert stop_rule < NOW

    capabilities.load(path)  # the writing load: the timeout retires the row at its stop rule
    row = _raw(path, "held")
    assert row["status"] == "retired"
    timeout = row["event_history"][-1]
    assert timeout["cause"] == capabilities.EXPIRY_CAUSE
    assert timeout["condition_never_arrived"] == {
        "probe": STUB,
        "measure": "n >= 20 graded",
        "held_since": held_at,
    }

    report = renewal_conditions.read(now=NOW, path=path)
    (only,) = report["rows"]
    assert only["never_arrived"] is True and only["state"] == "waiting"
    assert report["never_arrived"] == 1
    assert "stop rule passed, never arrived 1" in renewal_conditions.format_line(report)


def test_a_condition_that_arrives_after_its_stop_rule_still_brings_the_row_back(
    tmp_path, _fixed_clock_and_stub_probe
):
    """The timeout is not a decision, so the condition stays pending and its drain stays open."""
    path = _ledger(tmp_path, held=_plain("held", status="shadow", expiry=NOW - 99 * DAY))
    capabilities.renew(
        "held",
        reason="hold",
        evidence_refs=["test#1"],
        path=path,
        timestamp=NOW - 100 * DAY,
        condition=_condition(),
    )
    capabilities.load(path)
    assert _raw(path, "held")["status"] == "retired"

    _fixed_clock_and_stub_probe.update(state="pass", line="stub: arrived late")
    done = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert [s["action"] for s in done["settled"]] == ["renewed"]
    row = _raw(path, "held")
    assert row["status"] == "shadow", "revived to the state the timeout interrupted"
    assert capabilities.pending_condition(row) is None


# ---------------------------------------------------------------------------------------------
# Each verdict settles the hold once, and says what it did.
# ---------------------------------------------------------------------------------------------


def test_a_failing_measure_with_on_fail_retire_retires_as_a_decision(
    tmp_path, _fixed_clock_and_stub_probe
):
    path = _ledger(tmp_path, held=_plain("held"), told=_plain("told"))
    for cid, on_fail in (("held", "retire"), ("told", "report")):
        capabilities.renew(
            cid,
            reason="hold",
            evidence_refs=["test#1"],
            path=path,
            timestamp=NOW - DAY,
            condition=_condition(on_fail=on_fail),
        )
    _fixed_clock_and_stub_probe.update(state="fail", line="stub: 10 of 21 against 0.75")
    done = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert sorted((s["capability_id"], s["action"]) for s in done["settled"]) == [
        ("held", "retired"),
        ("told", "reported"),
    ]
    retired = _raw(path, "held")
    assert retired["status"] == "retired"
    assert [e for e in retired["event_history"] if e["type"] == "transition"][-1]["cause"] == (
        capabilities.CONDITION_CAUSE
    )
    # A decision, never a timeout: renew must not undo it.
    assert capabilities.expiry_retirement(retired) is None
    assert "retired by a decision" in capabilities.renewal_blocker(retired, now=NOW)
    assert _raw(path, "told")["status"] == "wired"
    assert done["completed_held"] == 0


def test_a_pass_whose_renewal_is_refused_settles_and_keeps_the_row_to_its_stop_rule(
    tmp_path, _fixed_clock_and_stub_probe
):
    """Acting is still the renewal currency: a pass never bypasses `renewal_blocker`."""
    path = _ledger(tmp_path, held=_plain("held", last_invocation=NOW - DAY))
    capabilities.renew(
        "held",
        reason="hold",
        evidence_refs=["test#1"],
        path=path,
        timestamp=NOW - DAY,
        condition=_condition(),
    )
    expiry = _raw(path, "held")["expiry"]
    _fixed_clock_and_stub_probe.update(state="pass", line="stub: passed")
    done = renewal_conditions.settle(now=NOW, path=path, env={}, acting={"held": 0})
    (settled,) = done["settled"]
    assert settled["action"] == "kept_to_expiry"
    assert "acted_on 0" in settled["detail"]
    row = _raw(path, "held")
    assert row["expiry"] == expiry and row["status"] == "wired"
    assert capabilities.pending_condition(row) is None, "settled once, not re-read every day"
    assert done["completed_held"] == 0


def test_a_decision_after_the_hold_settles_it_as_decided(tmp_path):
    path = _ledger(tmp_path, held=_plain("held"))
    capabilities.renew(
        "held",
        reason="hold",
        evidence_refs=["test#1"],
        path=path,
        timestamp=NOW - 2 * DAY,
        condition=_condition(),
    )
    capabilities.transition(
        "held",
        "retired",
        reason="owner decision",
        evidence_refs=["owner#2"],
        path=path,
        timestamp=NOW - DAY,
    )
    report = renewal_conditions.read(now=NOW, path=path)
    assert [r["state"] for r in report["rows"]] == ["decided"]
    done = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert [s["action"] for s in done["settled"]] == ["decided"]
    assert _held(path, "held") is None


def test_unknown_is_never_a_fail_and_the_switch_makes_it_read_only(
    tmp_path, _fixed_clock_and_stub_probe
):
    path = _ledger(tmp_path, held=_plain("held"))
    capabilities.renew(
        "held",
        reason="hold",
        evidence_refs=["test#1"],
        path=path,
        timestamp=NOW - DAY,
        condition=_condition(on_fail="retire"),
    )
    _fixed_clock_and_stub_probe.update(state="raise")
    before = _raw(path, "held")
    done = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert [r["state"] for r in done["rows"]] == ["unmeasured"]
    assert "RuntimeError: source unreadable" in done["rows"][0]["line"]
    assert done["settled"] == [] and _raw(path, "held") == before

    _fixed_clock_and_stub_probe.update(state="fail", line="stub: failed")
    off = renewal_conditions.settle(
        now=NOW, path=path, env={renewal_conditions.SWITCH: "0"}, acting={}
    )
    assert off["applied"] is False and _raw(path, "held") == before
    assert off["completed_held"] == 1, "read-only still counts what it would settle"
    assert "read only" in renewal_conditions.format_line(off)


def test_the_drained_line_is_a_measured_zero_and_an_unreadable_ledger_is_not(tmp_path):
    path = _ledger(tmp_path, plain=_plain("plain"))
    drained = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert drained["status"] == "ok"
    assert drained["completed_held"] == 0  # a count, never its truthiness
    assert renewal_conditions.format_line(drained).startswith(
        "renewal conditions: completed but still held 0 "
    )
    missing = renewal_conditions.settle(now=NOW, path=tmp_path / "absent.json", env={}, acting={})
    assert missing["status"] == "unknown"
    assert renewal_conditions.format_line(missing).startswith("renewal conditions: NOT MEASURED")


# ---------------------------------------------------------------------------------------------
# The 13 renewals of 2026-10-04, migrated with the measures already decided for them.
# ---------------------------------------------------------------------------------------------

OCT_4 = calendar.timegm((2026, 10, 4, 15, 0, 0))


def test_the_migration_names_a_decided_measure_for_each_of_the_13_rows():
    assert len(renewal_conditions.MIGRATION) == 13
    for cid, condition in renewal_conditions.MIGRATION.items():
        assert cid in capabilities.KNOWN_GATES, cid
        stored = capabilities.validate_condition(
            condition, require_probe=condition["probe"] is not None
        )
        assert stored["measure"] and stored["source"], cid
        if condition.get("depends_on"):
            assert condition["depends_on"] in renewal_conditions.MIGRATION, cid
    # A row with no probe is one the owner has already decided: the reader settles it as decided.
    probeless = {cid for cid, c in renewal_conditions.MIGRATION.items() if c["probe"] is None}
    declared = {cid.removeprefix("capability:") for cid in capabilities.DECLARED_RETIREMENTS}
    assert probeless and probeless <= declared, probeless - declared


def test_a_migrated_row_whose_measure_completed_is_acted_on_at_the_first_read(
    tmp_path, monkeypatch
):
    cid = "local-model-profile-trial"
    monkeypatch.setitem(
        renewal_conditions.PROBES,
        renewal_conditions.MIGRATION[cid]["probe"],
        lambda params, **_: {"state": "pass", "line": "stub: 6 instances, every profile rated"},
    )
    path = _ledger(tmp_path, **{cid: _gate(cid, expiry=OCT_4 + DAY)})
    capabilities.renew(  # the 2026-10-04 shape: a date, no condition
        cid,
        reason="hold to the trial",
        evidence_refs=["Audits/2026-10-04"],
        path=path,
        timestamp=OCT_4,
    )
    assert _held(path, cid) is None
    assert renewal_conditions.migration_due(cid, _raw(path, cid)) is not None

    first = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert first["completed_held_before"] == 1 and first["completed_held"] == 0, first
    assert [(s["capability_id"], s["action"]) for s in first["settled"]] == [(cid, "renewed")]
    kinds = [e["type"] for e in _raw(path, cid)["event_history"]]
    assert kinds.count(capabilities.CONDITION_ATTACHED_EVENT) == 1
    assert kinds.count(capabilities.CONDITION_SETTLED_EVENT) == 1

    after = _raw(path, cid)
    second = renewal_conditions.settle(now=NOW + DAY, path=path, env={}, acting={})
    assert second["rows"] == [] and _raw(path, cid) == after, "attached and settled once"


def test_a_migrated_row_still_waiting_is_attached_once_and_keeps_its_stop_rule(
    tmp_path, monkeypatch
):
    cid = "thompson-hybrid-routing"
    monkeypatch.setitem(
        renewal_conditions.PROBES,
        renewal_conditions.MIGRATION[cid]["probe"],
        lambda params, **_: {"state": "waiting", "line": "stub: 40 of 100 graded per arm"},
    )
    path = _ledger(tmp_path, **{cid: _gate(cid, expiry=OCT_4 + DAY)})
    capabilities.renew(
        cid, reason="hold", evidence_refs=["Audits/2026-10-04"], path=path, timestamp=OCT_4
    )
    report = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    (row,) = report["rows"]
    assert row["state"] == "waiting" and row["stop_rule"] == OCT_4 + TTL
    assert row["stop_rule_on"] == "2027-01-02"
    held = _held(path, cid)
    assert held["held_since"] == OCT_4, "evidence since the hold counts, not since the attachment"
    assert held["condition"]["measure"] == renewal_conditions.MIGRATION[cid]["measure"]
    renewal_conditions.settle(now=NOW + DAY, path=path, env={}, acting={})
    kinds = [e["type"] for e in _raw(path, cid)["event_history"]]
    assert kinds.count(capabilities.CONDITION_ATTACHED_EVENT) == 1


def test_a_row_renewed_on_another_day_is_not_migrated(tmp_path):
    cid = "thompson-hybrid-routing"
    path = _ledger(tmp_path, **{cid: _gate(cid, expiry=NOW + DAY)})
    capabilities.renew(cid, reason="hold", evidence_refs=["x#1"], path=path, timestamp=NOW - DAY)
    assert renewal_conditions.migration_due(cid, _raw(path, cid)) is None
    assert renewal_conditions.read(now=NOW, path=path)["rows"] == []


# ---------------------------------------------------------------------------------------------
# Only the weekly tick writes the real ledger from switch review.
# ---------------------------------------------------------------------------------------------


def test_only_the_tick_flag_lets_switch_review_settle_the_real_ledger(monkeypatch, capsys):
    """2026-12-07: a test drove `switch_review.main()` with only the Brain isolated, and the review
    settled this branch's 13 attachments into the LIVE ledger. A live clock does not mark the tick;
    the flag `orchestrate.sh` passes does."""
    import switch_review

    seen = []
    monkeypatch.setenv("ORCH_VALUE_CHAIN_MONITOR", "0")
    monkeypatch.setenv("ORCH_DISABLE_STEPS", "issue-size-quality")
    monkeypatch.setattr(switch_review, "credential_exposure", lambda **_k: {"status": "disabled"})
    monkeypatch.setattr(
        switch_review, "fleet_delivery_measures", lambda **_k: {"status": "disabled"}
    )
    monkeypatch.setattr(switch_review.python_standard_audit, "snapshot", lambda: {})
    monkeypatch.setattr(
        switch_review, "review", lambda **kw: seen.append(kw) or {"generated_at": NOW}
    )
    assert switch_review.main(["--json", "--env", "process"]) == 0
    assert switch_review.main(["--json", "--env", "process", "--settle-renewal-conditions"]) == 0
    capsys.readouterr()
    assert [kw["settle_renewal_conditions"] for kw in seen] == [False, True]
    tick = (Path(__file__).resolve().parents[1] / "orchestrate.sh").read_text()
    assert "switch_args+=(--settle-renewal-conditions)" in tick
