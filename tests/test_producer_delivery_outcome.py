"""A producer winner's merged, durable PR scores `abcd-experiment`, and its promotion reaches durable.

THE DEFECTS (measured 2026-12-06 on the second producer trial). The trial launched 25 experiments
and delivered 8 winner PRs; 7 merged, and the Brain's durability sweep judged every merged one
durable. The capability's value-chain row still read outcome 0, and 6 promotions sat at `merged`
with durability "pending" for over a week. Three breaks, one per step of the delivery chain:

1. The link. A producer winner's promotion was linked by searching PR bodies for the candidate
   id. An agent rewrote one winner's body (Orchestrator#1498), the search found nothing, and the
   candidate was retired as stale although its PR had merged two hours after it opened. The
   producer opened that PR itself; its receipt's PR number is the delivery.
2. The edge. `default_mirror_outcome` lands a winner's outcome on its synthesis run, and a producer
   winner has none, so it recorded nothing. No run with an outcome ever carried the capability.
3. The latch. `exp_abcd.producer_followup` returned on a terminal receipt BEFORE reconciling, and
   `merged` is terminal for the producer. So `merged -> durable` never ran.

THE RULE THIS PINS. A producer winner links by its receipt's PR number, its delivery PR's
keepalive run carries one accepted `abcd-experiment` edge, and followup keeps reconciling a merged
receipt until the promotion is terminal. Each test has a deliberate break beside it."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

import capabilities
import capability_effectiveness as effectiveness
import exp_abcd
import feedback
import synthesis_promotion as promotion

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_synthesis_delivery_discovery import VERSIONS, _keepalive_run  # noqa: E402


@pytest.fixture
def brain(monkeypatch, tmp_path):
    """A private Brain and ledger, as `test_synthesis_delivery_discovery` builds them."""
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "feedback.db")
    monkeypatch.setattr(feedback, "_capability_daily_heartbeat", lambda *a, **k: None)
    ledger = tmp_path / "capabilities.json"
    row = capabilities._blank_capability("abcd-experiment")
    row["status"] = "shadow"
    promo = capabilities._blank_capability("synthesis-promotion")
    promo["status"] = "shadow"
    versions = {
        **VERSIONS,
        "synthesis-promotion": "cv:synthesis-promotion",
    }
    capabilities.save({"abcd-experiment": row, "synthesis-promotion": promo}, ledger)
    monkeypatch.setattr(
        feedback,
        "_resolve_capability_versions",
        lambda ids: [versions[i] for i in ids] if all(i in versions for i in ids) else [],
    )
    return ledger


MEMBER = {
    "agent": "claude",
    "arm_id": "agent-claude",
    "member_id": "agent-claude--member-01-claude",
    "ordinal": 0,
    "profile_id": None,
    "strategy": "single",
}


def _producer_candidate(tmp_path: Path, name: str = "tick-1-owner-repo-3") -> Path:
    """A producer winner at `candidate_ready`, built by the production compiler, plus its receipt."""
    root = tmp_path / name
    root.mkdir()
    meta = {
        "exp_id": name,
        "repo": "owner/repo",
        "base": "main",
        "producer": "experiment_producer",
        "subject": "owner/repo#3",
        "arms": [{"arm_id": "agent-claude", "agents": ["claude"], "members": [MEMBER]}],
        "members": [MEMBER],
    }
    (root / "meta.json").write_text(json.dumps(meta))
    receipt = {
        "candidate_id": f"experiment:{name}",
        "local_verify": {MEMBER["member_id"]: {"ok": True, "verified_commit": "abc"}},
    }
    state = promotion.compile_producer_candidate(root, meta, MEMBER, receipt, "abc")
    assert state["delivery_phase"] == "candidate_ready", state
    assert not (state.get("synthesis") or {}).get("run_id"), state["synthesis"]
    receipt.update(
        status="delegated_or_pr",
        pr_url="https://github.com/owner/repo/pull/77",
        pr_number=77,
        winner="claude",
        member_id=MEMBER["member_id"],
    )
    (root / "producer-delivery.json").write_text(json.dumps(receipt))
    return root


def _no_github(argv):
    raise AssertionError(f"the receipt's PR number needs no GitHub search: {argv}")


def test_receipt_pr_links_without_a_body_marker(brain, tmp_path):
    """Break 1: an agent rewrote the PR body; the receipt still names the PR."""
    root = _producer_candidate(tmp_path)
    pending = promotion.reconcile_producer_delivery(root, gh_fn=_no_github)
    assert "delivery_discovery:record_pending" in pending["actions"], pending["actions"]
    delivery = _keepalive_run(77)
    linked = promotion.reconcile_producer_delivery(root, gh_fn=_no_github)
    assert "delivery_linked:owner/repo#77" in linked["actions"], linked["actions"]
    assert linked["state"]["delivery"]["run_id"] == delivery


def test_receipt_without_a_pr_number_falls_back_to_marker_search(brain, tmp_path):
    root = _producer_candidate(tmp_path)
    receipt = json.loads((root / "producer-delivery.json").read_text())
    receipt.pop("pr_number")
    (root / "producer-delivery.json").write_text(json.dumps(receipt))
    searched = []

    def gh(argv):
        searched.append(argv)
        return {"error": "offline"}

    result = promotion.reconcile_producer_delivery(root, gh_fn=gh)
    assert searched, "a receipt without a PR number must still search"
    assert "delivery_discovery:unavailable" in result["actions"], result["actions"]


def test_merged_durable_winner_scores_the_capability_once(brain, tmp_path):
    """Break 2: the delivery PR's run carries the capability, so its judged outcome scores it."""
    root = _producer_candidate(tmp_path)
    delivery = _keepalive_run(77)
    promotion.reconcile_producer_delivery(root, gh_fn=_no_github)
    feedback.record_outcome(
        delivery, verifier_verdict="PASS", adjudicated_verdict="PASS", merged=True
    )
    merged = promotion.reconcile_producer_delivery(root, gh_fn=_no_github)["state"]
    assert merged["delivery_phase"] == "merged"
    assert merged["mirror_results"]["merged"]["recorded"] is True, merged["mirror_results"]
    feedback.record_outcome(
        delivery,
        verifier_verdict="PASS",
        adjudicated_verdict="PASS",
        merged=True,
        durability="durable",
    )
    durable = promotion.reconcile_producer_delivery(root, gh_fn=_no_github)["state"]
    assert durable["delivery_phase"] == "durable"
    assert durable["mirror_results"]["durable"].get("reused") is True

    with sqlite3.connect(feedback.DB_PATH) as conn:
        edges = conn.execute(
            "SELECT target_run_id, accepted, durability FROM influence_edges "
            "WHERE capability_id='abcd-experiment'"
        ).fetchall()
    assert edges == [(delivery, 1, "durable")], edges
    rep = effectiveness.measure(path=brain)
    arm = next(r for r in rep["rows"] if r["capability_id"] == "abcd-experiment")["accepted"]
    assert (arm["terminal"], arm["durable"], arm["no_outcome_path"]) == (1, 1, 0), arm


def test_a_non_producer_state_without_synthesis_still_records_nothing(brain, tmp_path):
    root = _producer_candidate(tmp_path)
    state = promotion.load_state(root)
    state.pop("producer")
    state["delivery"] = {"run_id": _keepalive_run(77), "ref": "owner/repo#77"}
    assert promotion.default_mirror_outcome(state, "merged") == {
        "recorded": False,
        "reason": "no synthesis run id",
    }


def _followup(root):
    meta = json.loads((root / "meta.json").read_text())
    return exp_abcd.producer_followup(
        root,
        meta,
        now=10_000,
        min_idle_s=0,
        eval_timeout=1,
        collect_fn=lambda *a: pytest.fail("collected a delivered experiment"),
        evaluate_fn=lambda *a: pytest.fail("judged a delivered experiment"),
        gh_fn=lambda argv: {"stdout": ""},
    )


def test_followup_keeps_reconciling_a_merged_receipt_until_durable(brain, tmp_path):
    """Break 3: `merged` is terminal for the producer, never for the promotion."""
    root = _producer_candidate(tmp_path)
    delivery = _keepalive_run(77)
    feedback.record_outcome(
        delivery, verifier_verdict="PASS", adjudicated_verdict="PASS", merged=True
    )
    _followup(root)
    receipt = json.loads((root / "producer-delivery.json").read_text())
    assert receipt["status"] == "merged", receipt
    assert promotion.load_state(root)["delivery_phase"] == "merged"
    feedback.record_outcome(
        delivery,
        verifier_verdict="PASS",
        adjudicated_verdict="PASS",
        merged=True,
        durability="durable",
    )
    result = _followup(root)
    assert result["status"] == "merged", result
    assert promotion.load_state(root)["delivery_phase"] == "durable"
    # A terminal promotion is not reconciled again.
    again = _followup(root)
    assert "delivery_link" not in again, again


def test_followup_tops_up_pre_credit_durable_producer_once(brain, tmp_path, monkeypatch):
    """A durable promotion mirrored before synthesis-promotion credit tops up once via followup."""
    recorded: list[dict] = []
    orig_resolve = feedback._resolve_capability_versions

    def resolve(ids):
        if all(i in {"abcd-experiment", "synthesis-promotion"} for i in ids):
            return [f"{i}@v1" for i in ids]
        return orig_resolve(ids)

    monkeypatch.setattr(feedback, "_resolve_capability_versions", resolve)
    monkeypatch.setattr(
        feedback,
        "record_influence_edge",
        lambda **k: recorded.append(k) or {"edge_id": f"e-promo-{len(recorded)}"},
    )
    root = _producer_candidate(tmp_path)
    delivery = _keepalive_run(77)
    promotion.reconcile_producer_delivery(root, gh_fn=_no_github)
    feedback.record_outcome(
        delivery, verifier_verdict="PASS", adjudicated_verdict="PASS", merged=True
    )
    promotion.reconcile_producer_delivery(root, gh_fn=_no_github)
    feedback.record_outcome(
        delivery,
        verifier_verdict="PASS",
        adjudicated_verdict="PASS",
        merged=True,
        durability="durable",
    )
    promotion.reconcile_producer_delivery(root, gh_fn=_no_github)
    state = promotion.load_state(root)
    assert state["delivery_phase"] == "durable"
    for row in (state.get("mirror_results") or {}).values():
        if isinstance(row, dict):
            row.pop("promotion_edge_ids", None)
            row.pop("promotion_edge", None)
    state_path = promotion.state_path(root)
    state_path.write_text(json.dumps(state))
    receipt = json.loads((root / "producer-delivery.json").read_text())
    receipt["status"] = "merged"
    (root / "producer-delivery.json").write_text(json.dumps(receipt))
    recorded.clear()
    first = _followup(root)
    assert "delivery_link" in first, first
    assert [r["capability_id"] for r in recorded] == ["synthesis-promotion"]
    topped = promotion.load_state(root)
    assert any(r.get("promotion_edge_ids") for r in topped["mirror_results"].values())
    recorded.clear()
    again = _followup(root)
    assert "delivery_link" not in again, again
    assert recorded == []
