"""Owner decisions of 2026-12-23: offers keep their declared order, and no start gets a subtask plan."""

import capabilities
import capability_advisor
import capability_propensity as cp
import lane_hooks


def _ledger(tmp_path):
    path = tmp_path / "capabilities.json"
    rows = {}
    for cid in ("switch-review", "capability-firing-monitor", "capability-activation-audit"):
        rows[cid] = capabilities._blank_capability(cid)
        rows[cid]["status"] = "generated"
    capabilities.save(rows, path)
    ref = "advice:earlier"  # the entry declared last is the only one with evidence
    cid = "capability-activation-audit"
    cp.record_trigger(cid, ref, path=path, metadata={"surface": "tick"})
    cp.record_usefulness(
        cid, ref, path=path, useful=True, provenance="machine_observed", judge="t", evidence="e"
    )
    return path


def _order(path):
    got = capability_advisor.advise("tick observers", surface="tick", path=path)
    return [e["capability_id"] for e in got["capabilities"] if e.get("bound")], got["capabilities"]


def test_offers_keep_the_declared_order_and_still_carry_their_scores(tmp_path, monkeypatch):
    path = _ledger(tmp_path)
    live = capabilities.load(path)
    declared = [c for c in capability_advisor.SURFACE_BINDINGS["tick"] if c in live]
    declared.remove("capability-propensity") if "capability-propensity" in declared else None
    credited = []
    monkeypatch.setattr(
        capabilities, "production_heartbeat", lambda cid, *a, **k: credited.append(cid)
    )
    order, entries = _order(path)
    assert order == declared and len(order) == 4
    assert all("propensity" in e for e in entries)
    cp._capability_heartbeat("invocation", "report")
    assert "capability-propensity" not in credited  # the score reports credit no retired row

    # Deleting the one record brings the ordering back.
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, "capability-propensity")
    assert _order(path)[0][0] == "capability-activation-audit" != declared[0]
    assert "capability-propensity" in credited


def test_the_large_issue_planner_is_offered_at_no_start():
    assert "epic-decomposition" in capabilities.DECLARED_RETIREMENTS
    assert "epic-decomposition" not in lane_hooks.bound_hooks()["opener:start"]
    assert "epic-decomposition" not in lane_hooks.LANE_FIT


def test_a_match_on_the_wording_does_not_jump_the_declared_order(tmp_path, monkeypatch):
    """The classifier finds codemod-campaign from the words; the surface declares repo-playbook first."""
    path = tmp_path / "capabilities.json"
    ids = ("repo-playbook", "codemod-campaign")
    capabilities.save({cid: capabilities._blank_capability(cid) for cid in ids}, path)
    monkeypatch.setitem(
        capability_advisor.SURFACE_BINDINGS, "fixture:order", dict.fromkeys(ids, "a reason")
    )
    task = "codemod rename across the whole tree"
    got = capability_advisor.advise(task, surface="fixture:order", path=path)
    offers = [e for e in got["capabilities"] if e.get("bound")]
    assert [e["capability_id"] for e in offers] == list(ids)
    assert offers[1]["matched_task_type"]  # it was matched, not only bound
