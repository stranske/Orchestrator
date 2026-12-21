"""local-model-profile-trial: the identity basis a placement may rest on (owner decision 2026-12-20).

The renewal probe required `identity_verified`, which no collector can produce, so the trial could
never pass. The owner accepted the CLI-reported identity for placement advice; learning stays off.
"""

from __future__ import annotations

import json

import model_profile_trial as mpt
import renewal_conditions as rc

CLI = {"authority": mpt.CLI_ROLLOUT_AUTHORITY}


def _attempt(model="gpt-x", reported="gpt-x", evidence=CLI):
    return {
        "requested_model": model,
        "reported_model": reported,
        "identity_evidence": evidence,
        "profile_id": "p1",
    }


def test_identity_basis_is_cli_reported_when_every_attempt_names_its_model():
    attempts = [_attempt(), _attempt()]
    assert mpt.trial_identity_basis(attempts, identity_verified=False) == "cli_reported"


def test_a_mismatched_or_missing_report_is_unverified():
    assert mpt.trial_identity_basis([_attempt(reported="other")], identity_verified=False) == (
        "unverified"
    )
    assert mpt.trial_identity_basis([_attempt(evidence={})], identity_verified=False) == (
        "unverified"
    )
    assert mpt.trial_identity_basis([], identity_verified=False) == "unverified"


def test_provider_verification_wins():
    assert mpt.trial_identity_basis([], identity_verified=True) == "provider_verified"


def _probe(tmp_path, monkeypatch, summary):
    path = tmp_path / "profile-trial.json"
    path.write_text(json.dumps(summary))
    monkeypatch.setattr(rc, "_program_artifact", lambda name: path)
    monkeypatch.setattr(mpt, "is_fixture_summary", lambda trial: False)
    return rc.profile_trial_complete({"instances_min": 2}, held_since=100, now=1000)


def _summary(**over):
    base = {
        "trial_created_ts": 500,
        "instance_count": 2,
        "quality_by_profile": {"a": 0.5, "b": 0.7},
        "identity_verified": False,
        "identity_basis": "cli_reported",
    }
    return {**base, **over}


def test_the_probe_passes_on_a_cli_reported_identity(tmp_path, monkeypatch):
    reading = _probe(tmp_path, monkeypatch, _summary())
    assert reading["state"] == "pass", reading
    assert "identity cli_reported" in reading["line"]


def test_the_probe_waits_on_an_unverified_identity(tmp_path, monkeypatch):
    reading = _probe(tmp_path, monkeypatch, _summary(identity_basis="unverified"))
    assert reading["state"] == "waiting"


def test_an_older_summary_without_the_basis_falls_back_to_the_verified_flag(tmp_path, monkeypatch):
    summary = _summary()
    del summary["identity_basis"]
    assert _probe(tmp_path, monkeypatch, summary)["state"] == "waiting"


def test_only_running_or_finalizing_counts_as_an_invocation():
    assert mpt.TRIAL_INVOCATION_COMMANDS == {"run-current", "finalize"}
