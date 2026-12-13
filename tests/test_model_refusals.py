"""A model the account's transport refuses is held from automatic selection until a probe answers.

On 2026-12-13 `codex-6.3-astra-high` / `-medium` were registered active and automatically selectable
while the ChatGPT-account transport refused their model on every call:
"The 'gpt-6.3-astra' model is not supported when using Codex with a ChatGPT account." The
subscription catalog lists the model `visibility: list`, with the same access fields as the models
that run, so only the refusal itself says it cannot run.

Latched-gate answers, pinned here:
1. What drains a hold: `probe_model_refusals`, a direct one-line request to that model.
2. It runs while the hold stands: it is not a routed job, so the hold cannot block it.
3. One key on both sides, (agent, model), and one interval, MODEL_REFUSAL_PROBE_INTERVAL_S.
4. Fully drained prints `refused 0, probe due 0`; a test reaches it. A hold no probe can drain is
   never written (`record_model_refusal` refuses an agent without a probe).
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from contextlib import closing

import pytest

import adapters
import execution_profiles
import model_profile_trial as trial
import rate_incidents
import router

REFUSAL = "The 'gpt-6.3-astra' model is not supported when using Codex with a ChatGPT account."


@pytest.fixture
def incident_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(rate_incidents, "HANDOFF", tmp_path)
    monkeypatch.setattr(rate_incidents, "INCIDENT_FILE", tmp_path / "incidents.ndjson")
    monkeypatch.setattr(rate_incidents, "LOCK_FILE", tmp_path / "incidents.lock")
    monkeypatch.setattr(rate_incidents, "SHED_DIR", tmp_path / "capacity-shed")
    return tmp_path


def _stream(message: str) -> str:
    return "\n".join(
        json.dumps(e)
        for e in (
            {"type": "thread.started", "thread_id": "t"},
            {"type": "turn.started"},
            {"type": "error", "message": message},
            {"type": "turn.failed", "error": {"message": message}},
        )
    )


def test_the_subscription_refusal_is_a_model_rejection_naming_its_model():
    assert rate_incidents.classify_provider_failure(REFUSAL) == (
        "model_rejected",
        "subscription_model_unsupported",
        "high",
    )
    assert rate_incidents.failed_model("codex", _stream(REFUSAL)) == "gpt-6.3-astra"
    # Prose about unsupported models is not a refusal.
    for prose in ("the model is not supported here", "Astra is not supported when using a VPN"):
        assert rate_incidents.classify_provider_failure(prose)[0] == "unknown"


def test_a_refused_run_holds_its_model_and_never_sheds_the_seat(incident_paths):
    result = rate_incidents.record_incident(
        agent="codex",
        surface="dispatcher.offload",
        category="model_rejected",
        status="recorded",
        run_id="run-refused",
        evidence=_stream(REFUSAL),
        timestamp=1_000,
    )
    assert result["shed"] is False
    assert not (rate_incidents.SHED_DIR / "codex").exists()
    held = rate_incidents.refused_models("codex")
    assert set(held) == {"gpt-6.3-astra"}
    assert (
        held["gpt-6.3-astra"]["probe_after"]
        == 1_000 + rate_incidents.MODEL_REFUSAL_PROBE_INTERVAL_S
    )


def test_an_agent_with_no_probe_is_never_held(incident_paths):
    rate_incidents.record_incident(
        agent="gemini",
        surface="test",
        category="model_rejected",
        run_id="g",
        evidence=REFUSAL,
    )
    assert rate_incidents.refused_models("gemini") == {}
    assert rate_incidents.record_model_refusal("gemini", "gemini-x") is False


def _profile(model: str) -> dict:
    return next(
        p
        for p in execution_profiles.profiles_for_agent("codex", include_explicit=True)
        if p["requested_model"] == model
    )


def test_automatic_selection_skips_a_refused_model_and_explicit_selection_does_not(
    incident_paths, monkeypatch
):
    monkeypatch.setattr(adapters, "tier_ceiling", lambda agent: None)
    astra = _profile("gpt-6.3-astra")
    sol = _profile("gpt-6.2-sol")
    assert adapters.automatic_profile_within_cap(astra)
    rate_incidents.record_model_refusal("codex", "gpt-6.3-astra", now=1_000)
    assert not adapters.automatic_profile_within_cap(astra)
    assert adapters.automatic_profile_within_cap(sol)
    # The router's candidate list drops it; an explicit profile id still resolves.
    entry = {"agent": "codex", "mode": "full", "late": False}
    routed = {p["profile_id"] for p in router._automatic_profiles(entry, transport="local")}
    assert astra["profile_id"] not in routed and sol["profile_id"] in routed
    assert execution_profiles.get_profile(astra["profile_id"])["requested_model"] == "gpt-6.3-astra"


def test_the_probe_drains_the_hold_and_the_drained_state_prints_zero(incident_paths):
    rate_incidents.record_model_refusal("codex", "gpt-6.3-astra", now=1_000)
    due = 1_000 + rate_incidents.MODEL_REFUSAL_PROBE_INTERVAL_S
    assert rate_incidents.model_refusal_counts(now=due - 1) == {
        "refused_models": 1,
        "probe_due": 0,
    }
    calls: list[tuple[str, str]] = []

    def refused(agent, model):
        calls.append((agent, model))
        return False, _stream(REFUSAL)

    assert rate_incidents.probe_model_refusals(now=due - 1, run=refused)[0]["probe"] == "not_due"
    assert calls == []
    rows = rate_incidents.probe_model_refusals(now=due, run=refused)
    assert rows[0]["probe"] == "still_refused" and calls == [("codex", "gpt-6.3-astra")]
    later = rate_incidents.refused_models("codex")["gpt-6.3-astra"]["probe_after"]
    assert later == due + rate_incidents.MODEL_REFUSAL_PROBE_INTERVAL_S
    rows = rate_incidents.probe_model_refusals(now=later, run=lambda a, m: (True, "OK"))
    assert rows == [{"agent": "codex", "model": "gpt-6.3-astra", "probe": "cleared"}]
    assert rate_incidents.refused_models("codex") == {}
    assert rate_incidents.model_refusal_counts(now=later) == {"refused_models": 0, "probe_due": 0}


def test_the_codex_probe_is_a_read_only_one_line_request():
    argv = rate_incidents.MODEL_REFUSAL_PROBE_ARGV["codex"]("gpt-6.3-astra", "Reply OK")
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert argv[argv.index("--model") + 1] == "gpt-6.3-astra"
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv


def test_the_probe_asks_the_binary_production_runs_the_model_on(monkeypatch):
    # 2026-12-13: PATH codex (0.174.0) refused gpt-6.3-astra; the bundled CLI production uses for
    # it (0.177.1) answered. A probe on the wrong binary keeps a working model held.
    monkeypatch.setattr(adapters, "profile_codex_binary", lambda model: f"/bundled/{model}")
    argv = rate_incidents.MODEL_REFUSAL_PROBE_ARGV["codex"]("gpt-6.3-astra", "Reply OK")
    assert argv[0] == "/bundled/gpt-6.3-astra"

    def unresolvable(_model):
        raise RuntimeError("no binary")

    monkeypatch.setattr(adapters, "profile_codex_binary", unresolvable)
    monkeypatch.setattr(adapters, "CODEX_PROFILE_BIN_EXPLICIT", False)
    assert rate_incidents.MODEL_REFUSAL_PROBE_ARGV["codex"]("gpt-6.3-astra", "Reply OK")[0] == (
        "codex"
    )


def test_invalid_explicit_codex_pin_keeps_refusal_without_launching(incident_paths, monkeypatch):
    model = "gpt-6.3-astra"
    missing = incident_paths / "missing-codex"
    path_codex = incident_paths / "codex"
    path_codex.touch(mode=0o755)
    monkeypatch.setenv("PATH", str(incident_paths))
    monkeypatch.setattr(adapters, "CODEX_PROFILE_BIN", missing)
    monkeypatch.setattr(adapters, "CODEX_PROFILE_BIN_EXPLICIT", True)
    launches: list[list[str]] = []

    def answering_substitute(argv, **_kwargs):
        launches.append(argv)
        return subprocess.CompletedProcess(argv, 0, "OK", "")

    monkeypatch.setattr(rate_incidents.subprocess, "run", answering_substitute)
    rate_incidents.record_model_refusal("codex", model, now=1_000)
    due = rate_incidents.refused_models("codex")[model]["probe_after"]
    rows = rate_incidents.probe_model_refusals(now=due)

    assert launches == []
    assert rows[0]["probe"] == "still_refused"
    assert "refusing an unresolved binary" in rows[0]["evidence"]
    assert rate_incidents.refused_models("codex")[model]["probe_after"] == (
        due + rate_incidents.MODEL_REFUSAL_PROBE_INTERVAL_S
    )


def test_placement_never_pairs_a_refused_model(incident_paths, tmp_path):
    high = [
        p
        for p in execution_profiles.profiles_for_agent("codex", include_explicit=True)
        if p.get("reasoning_effort") == "high" and trial.supported_profile(p["profile_id"])
    ]
    now = 2_000_000_000
    db = tmp_path / "brain.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE execution_profiles (profile_id TEXT, created_ts INTEGER)")
        conn.execute("CREATE TABLE runs (ts INTEGER, agent TEXT, routing_metadata TEXT)")
        conn.executemany(
            "INSERT INTO execution_profiles VALUES (?,?)",
            [(p["profile_id"], now - i) for i, p in enumerate(high)],
        )
        conn.commit()
    newest = high[0]
    assert trial.placement_pair(db=db, now=now)[0] == newest["profile_id"]
    rate_incidents.record_model_refusal("codex", newest["requested_model"], now=now)
    assert trial.placement_pair(db=db, now=now)[0] != newest["profile_id"]


def test_a_refused_trial_arm_records_the_hold(incident_paths):
    trial._record_transport_refusal({"run_id": "arm-2"}, REFUSAL)
    assert set(rate_incidents.refused_models("codex")) == {"gpt-6.3-astra"}
    trial._record_transport_refusal({"run_id": "arm-3"}, "network unreachable")
    assert set(rate_incidents.refused_models("codex")) == {"gpt-6.3-astra"}
