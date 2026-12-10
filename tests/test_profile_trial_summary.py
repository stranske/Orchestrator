import json

import pytest

import switch_review


def write_summary(tmp_path, monkeypatch, payload):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    path = tmp_path / "capability-program" / "profile-trial.json"
    path.parent.mkdir()
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize(
    "payload",
    [
        [],
        "bad",
        {"profile_count": "bad"},
        {"instance_count": "bad"},
        {"profile_count": float("inf")},
        {"cost_tokens_by_profile": [1]},
        {"quality_by_profile": [1]},
        {"cost_tokens_by_profile": {"p": []}},
        {"cost_tokens_by_profile": {"p": 3}},
    ],
)
def test_malformed_profile_summary_does_not_crash_report(tmp_path, monkeypatch, payload):
    write_summary(tmp_path, monkeypatch, payload)
    assert switch_review.profile_trial_summary_line() is None


def test_profile_cost_reports_both_token_directions(tmp_path, monkeypatch):
    write_summary(
        tmp_path,
        monkeypatch,
        {
            "profile_count": 2,
            "instance_count": 6,
            "identity_verified": True,
            "cost_tokens_by_profile": {
                "b": {"tokens_in": 20, "tokens_out": 9},
                "a": {"tokens_in": 12, "tokens_out": 7},
            },
            "quality_by_profile": {"a": 0.8, "b": 0.9},
        },
    )
    assert switch_review.profile_trial_summary_line() == (
        "profile trial: profiles 2, instances 6, identity verified Y, "
        "quality 0.8/0.9, cost 12in+7out/20in+9out"
    )


def test_missing_profile_cost_fields_remain_unknown(tmp_path, monkeypatch):
    write_summary(tmp_path, monkeypatch, {"cost_tokens_by_profile": {"p": {}}})
    assert "cost n/ain+n/aout" in switch_review.profile_trial_summary_line()


def test_quality_and_cost_share_one_profile_order(tmp_path, monkeypatch):
    write_summary(
        tmp_path,
        monkeypatch,
        {
            "profile_count": 2,
            "instance_count": 6,
            "identity_verified": True,
            "quality_by_profile": {"b": 0.9},
            "cost_tokens_by_profile": {
                "a": {"tokens_in": 1, "tokens_out": 2},
                "b": {"tokens_in": 3, "tokens_out": 4},
            },
        },
    )
    assert switch_review.profile_trial_summary_line() == (
        "profile trial: profiles 2, instances 6, identity verified Y, "
        "quality n/a/0.9, cost 1in+2out/3in+4out"
    )


def test_non_boolean_identity_does_not_count_as_verified(tmp_path, monkeypatch):
    write_summary(
        tmp_path,
        monkeypatch,
        {
            "profile_count": 2,
            "instance_count": 6,
            "identity_verified": "Y",
            "quality_by_profile": {"a": 0.8, "b": 0.9},
            "cost_tokens_by_profile": {
                "a": {"tokens_in": 12, "tokens_out": 7},
                "b": {"tokens_in": 20, "tokens_out": 9},
            },
        },
    )
    assert "identity verified N" in switch_review.profile_trial_summary_line()


def test_report_carries_the_profile_trial_line_once(tmp_path, monkeypatch):
    write_summary(
        tmp_path,
        monkeypatch,
        {
            "profile_count": 2,
            "instance_count": 6,
            "identity_verified": False,
            "quality_by_profile": {"a": 0.8, "b": 0.9},
            "cost_tokens_by_profile": {
                "b": {"tokens_in": 20, "tokens_out": 9},
                "a": {"tokens_in": 12, "tokens_out": 7},
            },
        },
    )
    rendered = switch_review.format_report(
        {
            "review_days": 7,
            "raise_count": 0,
            "held_off": [],
            "on_but_idle": [],
            "unconditioned": [],
            "mirror_drift": {"status": "ok"},
        }
    )
    lines = [line for line in rendered.splitlines() if line.startswith("profile trial:")]
    assert lines == [
        "profile trial: profiles 2, instances 6, identity verified N, "
        "quality 0.8/0.9, cost 12in+7out/20in+9out"
    ]


FIXTURE = {
    "updated_at": 2000,
    "trial_created_ts": 1000,
    "profile_count": 3,
    "instance_count": 3,
    "quality_by_profile": {"p": 0.9},
    "cost_tokens_by_profile": {"p": {"tokens_in": 12, "tokens_out": 4}},
}


def test_a_fixture_summary_reads_as_no_real_trial_in_every_reader(tmp_path, monkeypatch):
    """The live summary held a test's fixture (updated_at 2000) from 2026-12-08. No reader may
    print its numbers as a trial's: the weekly line, the renewal probe and the value chain all
    say there is no real trial yet, by one rule (model_profile_trial.is_fixture_summary)."""
    import model_profile_trial
    import renewal_conditions
    import value_chain_monitor

    write_summary(tmp_path, monkeypatch, FIXTURE)
    line = switch_review.profile_trial_summary_line()
    assert line.startswith("profile trial: no real trial yet") and "instances 3" not in line
    reading = renewal_conditions.profile_trial_complete({}, held_since=0, now=1_800_000_000)
    assert reading["state"] == "unmeasured" and "no real trial yet" in reading["line"]
    rows = value_chain_monitor._artifact_populations(1_800_000_000, state_dir=tmp_path)
    assert rows["local-model-profile-trial"]["usable"] is None
    # A real-era stamp is a trial: its numbers are read as before.
    real = {**FIXTURE, "updated_at": model_profile_trial.FIXTURE_EPOCH + 1}
    assert not model_profile_trial.is_fixture_summary(real)
    (tmp_path / "capability-program" / "profile-trial.json").write_text(json.dumps(real))
    assert "instances 3" in switch_review.profile_trial_summary_line()
    assert not model_profile_trial.is_fixture_summary({"profile_count": 1})  # no stamp: not judged
    assert not model_profile_trial.is_fixture_summary({"updated_at": True})
