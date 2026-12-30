"""Only the deployed tick reconciles the live finding record (2026-12-20).

An agent's worktree ran `reconcile` from unmerged code against the live state dir and closed five
finding issues, four of them ones it never worked on.
"""

from __future__ import annotations

import json
from pathlib import Path

import instrument_findings as inf

LIVE = inf.LIVE_STATE_DIR
CHECKOUT = lambda: None  # noqa: E731 - exec_mirror_shape() for a checkout
MIRROR = lambda: "flat, not a repository"  # noqa: E731


def test_a_checkout_is_refused_against_the_live_state_dir():
    reason = inf.live_state_refusal(LIVE, env={}, mirror_shape=CHECKOUT)
    assert reason and reason.startswith("refused:")


def test_the_deployed_mirror_may_reconcile_live():
    assert inf.live_state_refusal(LIVE, env={}, mirror_shape=MIRROR) is None


def test_a_scratch_state_dir_is_never_refused(tmp_path: Path):
    assert inf.live_state_refusal(tmp_path, env={}, mirror_shape=CHECKOUT) is None


def test_the_override_lets_a_checkout_through():
    env = {inf.CHECKOUT_OVERRIDE: "1"}
    assert inf.live_state_refusal(LIVE, env=env, mirror_shape=CHECKOUT) is None


def test_reconcile_stops_before_any_github_call(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(
        inf, "live_state_refusal", lambda state_dir, env, mirror_shape=None: "refused: test"
    )

    def gh(args):
        calls.append(args)
        return True, "[]", ""

    result = inf.reconcile("capability-firing-monitor", gh=gh, state_dir=LIVE, env={})
    assert result["skipped"] == "refused: test"
    assert calls == []


def test_issue_bodies_tell_agents_not_to_reconcile_themselves():
    body = inf.issue_body(
        {"capability_id": "x", "kind": "regressed", "detail": {}}, "capability-firing-monitor", 0
    )
    assert "Do not run the observer with `--record`" in body


def test_a_dry_run_never_consults_the_guard_and_never_writes(monkeypatch):
    def guard(*_a, **_k):
        raise AssertionError("a dry run must not consult the live-state guard")

    monkeypatch.setattr(inf, "live_state_refusal", guard)
    monkeypatch.setattr(inf, "live_artifact_refusal", guard)
    monkeypatch.setattr(
        inf,
        "read_findings",
        lambda instrument, state_dir=None, now=None: {"findings": [], "generated_at": 1},
    )
    monkeypatch.setattr(inf, "load_record", lambda state_dir=None: {"findings": {}, "runs": {}})
    writes: list[object] = []
    monkeypatch.setattr(inf, "_write_record", lambda data, state_dir=None: writes.append(data))
    mutations: list[list[str]] = []

    writing = {"create", "close", "reopen", "edit", "comment", "-X", "--method", "-f", "--field"}

    def gh(args):
        if writing & set(args):
            mutations.append(args)
        return True, "[]", ""

    result = inf.reconcile("capability-firing-monitor", gh=gh, state_dir=LIVE, env={}, dry_run=True)
    assert "skipped" not in result, result
    assert mutations == []
    assert writes == []


def test_an_unresolvable_state_dir_is_refused(monkeypatch):
    def boom(self, strict=False):
        raise OSError("loop")

    monkeypatch.setattr(Path, "resolve", boom)
    reason = inf.live_state_refusal(Path("/somewhere"), env={}, mirror_shape=CHECKOUT)
    assert reason and reason.startswith("refused: could not resolve")


def test_a_checkout_cannot_stamp_a_live_observer_artifact(monkeypatch, tmp_path):
    from test_instrument_findings import _firing

    monkeypatch.setattr(inf, "LIVE_STATE_DIR", tmp_path)
    _firing(tmp_path)
    out = inf.stamp_observer_artifact(inf.FIRING, state_dir=tmp_path, env={}, mirror_shape=CHECKOUT)
    assert out["skipped"].startswith("refused:")
    assert inf.OBSERVER_EXEC_MIRROR not in (tmp_path / inf.ARTIFACTS[inf.FIRING]).read_text()


def test_live_artifact_refusal_and_stamp_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setattr(inf, "LIVE_STATE_DIR", tmp_path)
    artifact_path = tmp_path / inf.ARTIFACTS[inf.FIRING]
    artifact_path.write_text("[]")

    checkout_reason = inf.live_artifact_refusal(
        inf.FIRING, state_dir=tmp_path, env={}, mirror_shape=CHECKOUT
    )
    assert checkout_reason and checkout_reason.startswith("refused:")

    non_obj_reason = inf.live_artifact_refusal(
        inf.FIRING, state_dir=tmp_path, env={}, mirror_shape=MIRROR
    )
    assert non_obj_reason and "not a JSON object" in non_obj_reason

    non_obj_stamp = inf.stamp_observer_artifact(
        inf.FIRING, state_dir=tmp_path, env={}, mirror_shape=MIRROR
    )
    assert "not a JSON object" in non_obj_stamp["skipped"]

    def boom(self, strict=False):
        raise OSError("loop")

    monkeypatch.setattr(Path, "resolve", boom)
    unresolvable = inf.live_artifact_refusal(
        inf.FIRING, state_dir=Path("/somewhere"), env={}, mirror_shape=MIRROR
    )
    assert unresolvable and unresolvable.startswith("refused: could not resolve")


def test_the_december_20_sequence_checkout_reconcile_and_poisoned_artifacts(monkeypatch, tmp_path):
    """2026-12-20: checkout observer output + reconcile closed live issues; poison must not repeat."""
    from test_instrument_findings import ENV, NOW, FakeGH, _firing

    monkeypatch.setattr(inf, "LIVE_STATE_DIR", tmp_path)
    gh = FakeGH()
    _firing(tmp_path)
    assert (
        inf.stamp_observer_artifact(inf.FIRING, state_dir=tmp_path, env={}, mirror_shape=MIRROR)[
            "stamped"
        ]
        == MIRROR()
    )
    inf.reconcile(inf.FIRING, gh=gh, now=NOW, state_dir=tmp_path, env=ENV, mirror_shape=MIRROR)
    (issue,) = gh.issues.values()
    finding_key = inf.key(inf.FIRING, "adversarial-review", "regressed")
    assert issue["state"] == "open"
    record = inf.load_record(tmp_path)
    assert record is not None and record["findings"][finding_key]["cleared_ts"] is None

    # Unmerged checkout overwrites live observer artifact and tries to reconcile directly.
    calls_before = len(gh.calls)
    _firing(tmp_path, ts=NOW + 60, regressed=())
    refused = inf.reconcile(
        inf.FIRING, gh=gh, now=NOW + 60, state_dir=tmp_path, env=ENV, mirror_shape=CHECKOUT
    )
    assert refused["skipped"].startswith("refused:")
    assert issue["state"] == "open"
    assert len(gh.calls) == calls_before
    record = inf.load_record(tmp_path)
    assert record is not None and record["findings"][finding_key]["cleared_ts"] is None

    # Later deployed tick tries to reconcile that unstamped artifact: must refuse without closing
    # the issue or recording a clearance.
    blocked = inf.reconcile(
        inf.FIRING, gh=gh, now=NOW + 60, state_dir=tmp_path, env=ENV, mirror_shape=MIRROR
    )
    assert inf.OBSERVER_EXEC_MIRROR in blocked["skipped"]
    assert issue["state"] == "open"
    assert len(gh.calls) == calls_before
    record = inf.load_record(tmp_path)
    assert record is not None and record["findings"][finding_key]["cleared_ts"] is None

    # Stale or mismatched stamp is also refused.
    artifact_path = tmp_path / inf.ARTIFACTS[inf.FIRING]
    payload = json.loads(artifact_path.read_text())
    payload[inf.OBSERVER_EXEC_MIRROR] = "stale-or-other-tree"
    artifact_path.write_text(json.dumps(payload))
    stale_blocked = inf.reconcile(
        inf.FIRING, gh=gh, now=NOW + 60, state_dir=tmp_path, env=ENV, mirror_shape=MIRROR
    )
    assert inf.OBSERVER_EXEC_MIRROR in stale_blocked["skipped"]
    assert issue["state"] == "open"
    assert len(gh.calls) == calls_before
    record = inf.load_record(tmp_path)
    assert record is not None and record["findings"][finding_key]["cleared_ts"] is None

    # Deployed tick stamps its own artifact and reconciles: reaches both closure and clearance.
    inf.stamp_observer_artifact(inf.FIRING, state_dir=tmp_path, env={}, mirror_shape=MIRROR)
    cleared = inf.reconcile(
        inf.FIRING, gh=gh, now=NOW + 60, state_dir=tmp_path, env=ENV, mirror_shape=MIRROR
    )
    assert (cleared["findings"], cleared["closed"], issue["state"]) == (0, 1, "closed")
    record = inf.load_record(tmp_path)
    assert record is not None and record["findings"][finding_key]["cleared_ts"] == NOW + 60
