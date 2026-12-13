"""The CLI-reported identity path and the placement pair (2026-12-13).

codex-cli 0.174.0 stopped emitting ``server_model`` and ``response.completed`` on
``exec --json``: a live stream now carries ``thread.started``, ``turn.*`` and ``item.*``
with usage only, so every arm refused ``provider_resolved_identity_unavailable`` and no
trial could finish. CLAUDE.md §2 allows exactly one other source: "A local Codex session
rollout may establish CLI-reported identity, but subscription execution has no independent
provider-resolved immutable identity; keep that field null and quarantine." These tests pin
that the rollout is read, that its model must equal the profile's, that the provider-resolved
fields stay null, and that such a result can never verify or ingest into the Brain.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from test_profile_trial_run import _final_message_ack_and_work, _seal, _sources

import execution_profiles
import feedback
import model_profile_trial as trial

THREAD = "019b1c2d-3e4f-7a8b-9c0d-1e2f3a4b5c6d"


def _live_stream(thread_id: str = THREAD) -> str:
    """The 0.174.0 shape: no provider witness anywhere."""
    return (
        "\n".join(
            json.dumps(event)
            for event in (
                {"type": "thread.started", "thread_id": thread_id},
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
                {"type": "turn.completed", "usage": {"input_tokens": 11, "output_tokens": 2}},
            )
        )
        + "\n"
    )


def _rollout(model: str, effort: str | None = "high") -> str:
    payload: dict = {"model": model, "cwd": "/scratch"}
    if effort is not None:
        payload["effort"] = effort
    return json.dumps({"type": "turn_context", "payload": payload}) + "\n"


def _run(tmp_path, monkeypatch, *, rollout_for, profile_ids=None):
    state, experiments = _seal(tmp_path)
    orchestrator, workflows = _sources(tmp_path)
    monkeypatch.setenv("ORCH_STATE_DIR", str(state))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "quarantine-feedback.db")
    manifest = trial.build_current_recurring_trial(
        orchestrator,
        workflows,
        seed=14,
        now=1000,
        capacity_state="ok",
        state_dir=state,
        experiments_root=experiments,
        profile_ids=profile_ids,
    )
    by_stream: dict[str, dict] = {}

    def execute(request, _prompt):
        stream = _live_stream(f"0000{int(request['launch_ordinal']):04d}-aaaa")
        by_stream[stream] = request
        final = _final_message_ack_and_work(manifest, request, include_work=True)
        return stream, final, "codex-cli 0.174.0"

    published = trial.run_current_recurring_trial(
        orchestrator,
        workflows,
        seed=14,
        now=1000,
        capacity_state="ok",
        state_dir=state,
        experiments_root=experiments,
        state_path=tmp_path / "outside-state.json",
        artifact_dir=tmp_path / "artifacts",
        execute=execute,
        profile_ids=profile_ids,
        rollout_lookup=lambda stream: rollout_for(by_stream[stream]),
    )
    return state, manifest, published


def test_a_rollout_identity_publishes_the_summary_with_provider_identity_null(
    tmp_path, monkeypatch
):
    state, manifest, published = _run(
        tmp_path, monkeypatch, rollout_for=lambda req: _rollout(req["requested_model"])
    )
    summary = json.loads((state / "capability-program" / "profile-trial.json").read_text())
    assert published["attempt_count"] == 6
    assert published["identity_verified"] is False
    assert published["brain_ingest_enabled"] is False
    assert summary["brain_ingest_enabled"] is False
    assert (summary["profile_count"], summary["instance_count"]) == (2, 6)
    for profile_id in trial.CURRENT_TRIAL_PROFILE_IDS:
        assert summary["provider_resolved_identity_by_profile"][profile_id] == {
            "provider": None,
            "model": None,
        }
    artifacts = list((tmp_path / "artifacts").glob("identity-*.json"))
    assert len(artifacts) == 6
    for path in artifacts:
        body = json.loads(path.read_text(encoding="utf-8"))
        assert body["provenance"] == trial.CLI_ROLLOUT_AUTHORITY
        assert body["provider_resolved_model"] is None
        assert body["provider_resolved_provider"] is None
        assert body["cli_reported_model"] in {r["requested_model"] for r in manifest["requests"]}
    with closing(sqlite3.connect(tmp_path / "quarantine-feedback.db")) as conn:
        rows = conn.execute(
            "SELECT reported_model,resolved_provider,resolved_model FROM execution_attempts"
        ).fetchall()
        assert len(rows) == 6
        assert all(row[0] and row[1:] == (None, None) for row in rows)
        assert conn.execute("SELECT COUNT(*) FROM profile_trial_ingests").fetchone()[0] == 0


@pytest.mark.parametrize(
    "rollout_for, message",
    [
        (lambda req: _rollout(req["requested_model"] + "-other"), "CLI reported a different"),
        (lambda req: _rollout(req["requested_model"], effort="low"), "reasoning effort"),
        (lambda req: None, "provider_resolved_identity_unavailable"),
        (lambda req: "{}\n", "provider_resolved_identity_unavailable"),
    ],
)
def test_a_missing_or_disagreeing_rollout_publishes_nothing(
    tmp_path, monkeypatch, rollout_for, message
):
    with pytest.raises(ValueError, match=message):
        _run(tmp_path, monkeypatch, rollout_for=rollout_for)
    state = tmp_path / "state"
    assert not (state / "capability-program" / "profile-trial.json").exists()
    assert not (tmp_path / "quarantine-feedback.db").exists()


def test_the_rollout_is_found_by_the_streams_thread_id(tmp_path):
    day = tmp_path / "sessions" / "2026" / "12" / "13"
    day.mkdir(parents=True)
    (day / f"rollout-2026-12-13T09-00-00-{THREAD}.jsonl").write_text(
        _rollout("gpt-x"), encoding="utf-8"
    )
    assert trial.codex_rollout_text(_live_stream(), codex_home=tmp_path) == _rollout("gpt-x")
    # No thread id, a path-shaped id, or two ids in one stream: no identity source.
    assert trial.codex_rollout_text("{}\n", codex_home=tmp_path) is None
    assert trial.codex_rollout_text(_live_stream("../../etc"), codex_home=tmp_path) is None
    both = _live_stream() + _live_stream("019b1c2d-0000-0000-0000-000000000000")
    assert trial.codex_rollout_text(both, codex_home=tmp_path) is None


def test_a_cli_identity_that_claims_provider_resolution_is_refused(tmp_path, monkeypatch):
    """Forged: the CLI authority with the provider fields filled from the CLI's own claim."""
    state, experiments = _seal(tmp_path)
    orchestrator, workflows = _sources(tmp_path)
    monkeypatch.setenv("ORCH_STATE_DIR", str(state))
    manifest = trial.build_current_recurring_trial(
        orchestrator,
        workflows,
        seed=14,
        now=1000,
        capacity_state="ok",
        state_dir=state,
        experiments_root=experiments,
    )
    sessions = [
        {
            "run_id": req["run_id"],
            "session_text": _live_stream(),
            "final_text": _final_message_ack_and_work(manifest, req, include_work=True),
            "rollout_text": _rollout(req["requested_model"]),
        }
        for req in manifest["requests"]
    ]
    results = trial.results_from_codex_sessions(
        manifest,
        sessions,
        artifact_dir=tmp_path / "artifacts",
        cli_version="codex-cli 0.174.0",
        runner_version="codex-exec-read-only",
    )
    trial._validate_results(manifest, results)  # the honest result validates
    forged = json.loads(json.dumps(results))
    attempt = forged["attempts"][0]
    attempt["provider_resolved_provider"] = "openai"
    attempt["provider_resolved_model"] = attempt["reported_model"]
    with pytest.raises(ValueError, match="cannot claim provider resolution"):
        trial._validate_results(manifest, forged)
    verified = json.loads(json.dumps(results))
    verified["identity_verified"] = True
    with pytest.raises(ValueError, match="cannot be verified"):
        trial._validate_results(manifest, verified)


def _placement_db(path: Path, created: dict[str, int], routed: dict[str, int], now: int) -> Path:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE execution_profiles (profile_id TEXT, created_ts INTEGER)")
        conn.execute("CREATE TABLE runs (ts INTEGER, agent TEXT, routing_metadata TEXT)")
        conn.executemany("INSERT INTO execution_profiles VALUES (?,?)", created.items())
        for pid, count in routed.items():
            conn.executemany(
                "INSERT INTO runs VALUES (?,?,?)",
                [(now - 3600, "codex", json.dumps({"selected_profile_id": pid}))] * count,
            )
        # Outside the incumbent window: never counted.
        conn.execute(
            "INSERT INTO runs VALUES (?,?,?)",
            (
                now - trial.PLACEMENT_INCUMBENT_WINDOW_S - 1,
                "codex",
                json.dumps({"selected_profile_id": "stale"}),
            ),
        )
        conn.commit()
    return path


def test_the_placement_pair_is_the_newest_profile_against_the_most_routed_one(tmp_path):
    high = [
        p["profile_id"]
        for p in execution_profiles.profiles_for_agent("codex", include_explicit=True)
        if p.get("reasoning_effort") == "high" and trial.supported_profile(p["profile_id"])
    ]
    assert len(high) >= 3
    newest, busy, quiet = high[0], high[1], high[2]
    now = 2_000_000_000
    db = _placement_db(
        tmp_path / "brain.db",
        {newest: now - 10, busy: now - 10_000, quiet: now - 5_000},
        {busy: 7, quiet: 2, newest: 1},
        now,
    )
    new, incumbent, evidence = trial.placement_pair(db=db, now=now)
    assert (new, incumbent) == (newest, busy)
    assert evidence["incumbent_runs"] == 7


def test_a_placement_pair_publishes_a_trial_of_that_pair(tmp_path, monkeypatch):
    high = [
        p["profile_id"]
        for p in execution_profiles.profiles_for_agent("codex", include_explicit=True)
        if p.get("reasoning_effort") == "high"
        and trial.supported_profile(p["profile_id"])
        and p["profile_id"] not in trial.CURRENT_TRIAL_PROFILE_IDS
    ]
    pair = (high[0], high[1])
    state, manifest, published = _run(
        tmp_path,
        monkeypatch,
        rollout_for=lambda req: _rollout(req["requested_model"]),
        profile_ids=pair,
    )
    assert sorted(manifest["selected_profile_ids"]) == sorted(pair)
    summary = json.loads((state / "capability-program" / "profile-trial.json").read_text())
    assert set(summary["quality_by_profile"]) == set(pair)


def test_an_unregistered_or_retired_profile_cannot_be_trialled():
    assert not trial.supported_profile("codex-not-registered")
    # The frozen sets stay accepted (their recorded layouts must still validate); any other
    # retired id is refused.
    frozen = set(trial.EXPECTED_PROFILE_IDS) | set(trial.LEGACY_PROFILE_IDS)
    for retired in set(execution_profiles.PROFILE_RETIREMENTS) - frozen:
        assert not trial.supported_profile(retired)


def test_placement_reads_production_routing_while_the_trial_writes_quarantine(
    tmp_path, monkeypatch
):
    """The live run on 2026-12-13 stopped before any arm: with ORCH_FEEDBACK_DB on the quarantine
    store, placement read that empty store ("unable to open database file")."""
    monkeypatch.setattr(feedback, "LOCAL_RUNTIME", tmp_path / "runtime")
    monkeypatch.setenv("ORCH_FEEDBACK_DB", str(tmp_path / "profile-trial-quarantine.db"))
    assert trial.production_brain_path() == tmp_path / "runtime" / "feedback" / "orchestrator.db"
    monkeypatch.setenv("ORCH_FEEDBACK_DB", str(tmp_path / "private.db"))
    assert trial.production_brain_path() == tmp_path / "private.db"


def test_a_failed_arm_names_the_providers_refusal():
    refused = "The 'gpt-6.3-astra' model is not supported when using Codex with a ChatGPT account."
    stream = "\n".join(
        json.dumps(event)
        for event in (
            {"type": "thread.started", "thread_id": THREAD},
            {"type": "turn.started"},
            {"type": "error", "message": refused},
            {"type": "turn.failed", "error": {"message": refused}},
        )
    )
    assert trial.codex_failure_reason(stream) == refused
    assert trial.codex_failure_reason("") == "no provider message in the session stream"
    assert trial.codex_failure_reason(None) == "no provider message in the session stream"
    assert trial.codex_failure_reason("panic: not json\n") == "the session stream is not JSONL"


@pytest.mark.parametrize("path_fallback", [False, True], ids=["production", "path-fallback"])
def test_a_trial_arm_runs_on_the_binary_production_runs_its_model_on(
    tmp_path, monkeypatch, path_fallback
):
    """No --codex-bin: each arm gets the production binary or a resolved PATH fallback.
    On 2026-12-13 a placement arm on PATH codex 0.174.0 was refused gpt-6.3-astra, which the
    bundled CLI production uses answered."""
    import adapters

    path_codex = tmp_path / "bin" / "codex"
    if path_fallback:
        path_codex.parent.mkdir()
        path_codex.touch(mode=0o755)
        monkeypatch.setenv("PATH", str(path_codex.parent))
        monkeypatch.setattr(adapters, "CODEX_PROFILE_BIN_EXPLICIT", False)

        def unresolvable(_model):
            raise RuntimeError("no binary")

        monkeypatch.setattr(adapters, "profile_codex_binary", unresolvable)
    else:
        monkeypatch.setattr(adapters, "profile_codex_binary", lambda model: f"/bundled/{model}")
    state, experiments = _seal(tmp_path)
    orchestrator, workflows = _sources(tmp_path)
    monkeypatch.setenv("ORCH_STATE_DIR", str(state))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "quarantine-feedback.db")
    kwargs = dict(
        seed=14, now=1000, capacity_state="ok", state_dir=state, experiments_root=experiments
    )
    manifest = trial.build_current_recurring_trial(orchestrator, workflows, **kwargs)
    binaries: dict[str, str] = {}
    by_stream: dict[str, dict] = {}

    def fake_exec(binary, request, _prompt, _workdir):
        binaries[request["requested_model"]] = str(binary)
        stream = _live_stream(f"0000{int(request['launch_ordinal']):04d}-aaaa")
        by_stream[stream] = request
        final = _final_message_ack_and_work(manifest, request, include_work=True)
        return stream, final, "codex-cli 0.177.1"

    monkeypatch.setattr(trial, "execute_codex_read_only", fake_exec)
    trial.run_current_recurring_trial(
        orchestrator,
        workflows,
        **kwargs,
        state_path=tmp_path / "outside-state.json",
        artifact_dir=tmp_path / "artifacts",
        rollout_lookup=lambda stream: _rollout(by_stream[stream]["requested_model"]),
    )
    assert binaries
    assert binaries == {
        model: str(path_codex) if path_fallback else f"/bundled/{model}" for model in binaries
    }
