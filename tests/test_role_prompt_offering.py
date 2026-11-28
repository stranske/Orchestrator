"""Batch authoring reaches its callers without scoring wrong-moment offers as failures."""

import json

import pytest
from test_role_prompt_batch import BODY, proposal

import capabilities
import capability_advisor as advisor
import capability_propensity as propensity
import dispatcher
import feedback
import roles


def ledger(tmp_path):
    path = tmp_path / "capabilities.json"
    row = capabilities._blank_capability("role-prompt")
    row["status"] = "generated"
    capabilities.save({"role-prompt": row}, path)
    return path


def test_research_program_surface_keeps_its_binding_but_never_offers_the_retired_role(tmp_path):
    """role-prompt was retired on 2026-11-28 (pre-committed replay: 8/31 first-try fleet-validator
    passes against a bar of 22/31). Its surface bindings stay as history, but the advisor names it
    as not live and never offers or records it."""
    path = ledger(tmp_path)
    assert capabilities.load(path)["role-prompt"]["status"] == "retired"
    assert "research-program" in advisor.consult_keys()
    for surface in ("research-program", "repo-audit:phase-4"):
        assert "batch" in advisor.SURFACE_BINDINGS[surface]["role-prompt"].lower()
        for task in ("Author a batch of three issue bodies from verified findings", "qzxv"):
            result = advisor.advise(task, surface=surface, path=path, record=False)
            assert "role-prompt" not in {row["capability_id"] for row in result["capabilities"]}
            assert "role-prompt" in result["bound_not_live"].get("retired", []), result
            before = capabilities.load(path, create=False)["role-prompt"]["event_history"]
            advisor.advise(f"{task} {surface}", surface=surface, path=path)
            after = capabilities.load(path, create=False)["role-prompt"]["event_history"]
            assert after == before, "a consult recorded a match on the retired role"


def test_wrong_moment_declines_never_demote(tmp_path, monkeypatch):
    path = ledger(tmp_path)
    rows = capabilities.load(path, create=False)
    reasons = (
        "single-body moment",
        "Single Body moment",
        "one-prompt request",
        "ONE PROMPT request",
        "no-batch work",
        "No Batch work",
        "single-prompt request",
        "SINGLE PROMPT request",
        "one-body request",
        "One Body is cheaper by hand",
    )
    decline_count = len(reasons) * (propensity.DEMOTION_MIN_DECLINES + 1)
    # Old events remain byte-identical: only their read-time interpretation changes.
    for index in range(decline_count):
        rows["role-prompt"]["event_history"].append(
            {
                "type": "match",
                "ref": f"advice:old-{index}",
                "timestamp": capabilities._now(),
                "metadata": {
                    "source": propensity.DECLINE_SOURCE,
                    "surface": "orchestrate",
                    "decline_kind": "scope_too_small",
                    propensity.DECLINE_REASON_KEY: reasons[index % len(reasons)],
                },
            }
        )
    capabilities.save(rows, path)
    before = path.read_bytes()
    monkeypatch.setattr(propensity, "surface_records", lambda *a, **kw: [])
    report = propensity.detect(path=path)
    assert not [r for r in report["demotions"] if r["capability_id"] == "role-prompt"]
    counts = report["surfaces"]["orchestrate"]
    assert counts["declines_by_kind"]["role-prompt"] == {"wrong_moment": decline_count}
    assert counts["declines_demotable"] == {}
    assert path.read_bytes() == before
    assert propensity.DECLINE_KINDS["wrong_moment"]["demotable"] is False
    # Exercise new writes with both inferred kinds and an explicit wrong-moment kind.
    for kind in (propensity.DECLINE_KIND_DEFAULT, "scope_too_small", "wrong_moment"):
        for index, reason in enumerate(reasons):
            experiment_id = f"advice:new-{kind}-{index}"
            assert propensity.record_decline(
                "role-prompt",
                experiment_id,
                reason=reason,
                kind=kind,
                surface="orchestrate",
                path=path,
            )
            trial = next(
                t for t in propensity.experiments(path=path) if t["experiment_id"] == experiment_id
            )
            assert trial["decline_kinds"]["role-prompt"] == "wrong_moment"
            assert trial["declined_demotable"] == []
            decline_count += 1
    before = path.read_bytes()
    report = propensity.detect(path=path)
    assert not [r for r in report["demotions"] if r["capability_id"] == "role-prompt"]
    counts = report["surfaces"]["orchestrate"]
    assert counts["declines_by_kind"]["role-prompt"] == {"wrong_moment": decline_count}
    assert counts["declines_demotable"] == {}
    assert path.read_bytes() == before


def test_a_batch_counts_once_against_the_cycle_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(feedback, "_capability_daily_heartbeat", lambda *a, **kw: None)
    monkeypatch.setattr(roles, "_role_capability_event", lambda *a, **kw: None)
    calls = []
    monkeypatch.setattr(
        roles.dispatcher,
        "offload",
        lambda *a, **kw: calls.append(a)
        or {
            "output": json.dumps(proposal()),
            "exit": 0,
            "run_id": f"fake:{len(calls)}",
        },
    )
    roles.reset_role_invocation_counts()
    items = [{"target": f"owner/repo#{i}", "goal": f"Issue {i}"} for i in range(3)]
    kwargs = {"output": "issue_body", "backend": "cursor", "dispatch": True, "env": {}}
    try:
        result = roles.run_prompt_batch(items, **kwargs)
        assert result["selector"]["invocation_ordinal"] == 1
        assert result["selector"]["max_invocations"] == 1
        assert len(calls) == 3
        assert all(i["issue_body"] == BODY and not i["errors"] for i in result["items"])
        assert len({i["role_run_id"] for i in result["items"]}) == 3
        blocked = roles.run_prompt_batch(items, **kwargs)
        assert blocked["selector"]["reason"] == "per_cycle_invocation_cap"
        assert blocked["selector"]["invocation_ordinal"] == 1
        assert len(calls) == 3
        assert all(i["errors"] == ["per_cycle_invocation_cap"] for i in blocked["items"])
        manifest = roles.write_prompt_batch(blocked, tmp_path / "blocked")
        assert all(not i["valid"] and i["body_file"] is None for i in manifest["items"])
        roles.reset_role_invocation_counts()
        assert roles.run_prompt_batch(items, **kwargs)["selector"]["invoked"]
        assert len(calls) == 6

        # A configured cap must count decisions even when their batch sizes differ.
        roles.reset_role_invocation_counts()
        kwargs["env"] = {"ORCH_ROLE_MAX_PER_CYCLE": "2"}
        run_ids = set()
        for ordinal, batch in enumerate((items, items[:2]), 1):
            result = roles.run_prompt_batch(batch, **kwargs)
            assert result["selector"]["invoked"] is True
            assert result["selector"]["invocation_ordinal"] == ordinal
            assert result["selector"]["max_invocations"] == 2
            assert len(result["items"]) == len(batch)
            assert all(i["issue_body"] == BODY and not i["errors"] for i in result["items"])
            run_ids.update(i["role_run_id"] for i in result["items"])
        assert len(run_ids) == 5
        assert len(calls) == 11
        blocked = roles.run_prompt_batch(items, **kwargs)
        assert blocked["selector"]["invoked"] is False
        assert blocked["selector"]["reason"] == "per_cycle_invocation_cap"
        assert blocked["selector"]["invocation_ordinal"] == 2
        assert len(calls) == 11
        assert all(i["errors"] == ["per_cycle_invocation_cap"] for i in blocked["items"])
        manifest = roles.write_prompt_batch(blocked, tmp_path / "blocked-configured")
        assert all(not i["valid"] and i["body_file"] is None for i in manifest["items"])
    finally:
        roles.reset_role_invocation_counts()


@pytest.mark.parametrize("setting", [None, "0", "1"])
def test_delegate_logs_unset_role_activation_once_without_changing_default(
    monkeypatch, capsys, setting
):
    monkeypatch.delenv("ORCH_ROLE_SHADOW", raising=False)
    if setting is not None:
        monkeypatch.setenv("ORCH_ROLE_SHADOW", setting)
    monkeypatch.setattr(dispatcher, "delegate", lambda *a, **kw: {"ok": True})
    assert (
        dispatcher.main(
            ["delegate", "--agent", "codex", "--target", "owner/repo#1", "--prompt", "Work"]
        )
        == 0
    )
    assert capsys.readouterr().err == (
        "role activation off (ORCH_ROLE_SHADOW unset)\n" if setting is None else ""
    )
    assert roles._shadow_gate(None) is (setting == "1")


def test_single_body_declines_for_other_capabilities_keep_their_kind(tmp_path):
    path = tmp_path / "other-capabilities.json"
    row = capabilities._blank_capability("offload")
    row["status"] = "generated"
    row["event_history"].append(
        {
            "type": "match",
            "ref": "advice:historical-offload",
            "timestamp": capabilities._now(),
            "metadata": {
                "source": propensity.DECLINE_SOURCE,
                "surface": "closer-lane",
                "decline_kind": "scope_too_small",
                propensity.DECLINE_REASON_KEY: "a single-body read is too small",
            },
        }
    )
    capabilities.save({"offload": row}, path)
    before = path.read_bytes()
    historical = propensity.experiments(path=path)[0]
    assert historical["decline_kinds"]["offload"] == "scope_too_small"
    assert historical["declined_demotable"] == ["offload"]
    assert path.read_bytes() == before
    assert propensity.record_decline(
        "offload",
        "advice:new-offload",
        reason="a single-body read is too small",
        kind="scope_too_small",
        surface="closer-lane",
        path=path,
    )
    trial = next(
        t for t in propensity.experiments(path=path) if t["experiment_id"] == "advice:new-offload"
    )
    assert trial["decline_kinds"]["offload"] == "scope_too_small"
    assert trial["declined_demotable"] == ["offload"]
