"""The lab trial's summary: a test's fixture in the live file is never read as a real trial."""

import json

import model_profile_trial
import renewal_conditions

FIXTURE = {
    "updated_at": 2000,
    "trial_created_ts": 1000,
    "profile_count": 3,
    "instance_count": 3,
    "quality_by_profile": {"p": 0.9},
}


def test_a_fixture_summary_reads_as_no_real_trial(tmp_path, monkeypatch):
    """The live summary held a test's fixture (updated_at 2000) from 2026-12-08."""
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    program = tmp_path / "capability-program"
    program.mkdir()
    (program / "profile-trial.json").write_text(json.dumps(FIXTURE))
    reading = renewal_conditions.profile_trial_complete({}, held_since=0, now=1_800_000_000)
    assert reading["state"] == "unmeasured" and "no real trial yet" in reading["line"]
    # A real-era stamp is a trial.
    real = {**FIXTURE, "updated_at": model_profile_trial.FIXTURE_EPOCH + 1}
    assert not model_profile_trial.is_fixture_summary(real)
    assert not model_profile_trial.is_fixture_summary({"profile_count": 1})  # no stamp: not judged
    assert not model_profile_trial.is_fixture_summary({"updated_at": True})
