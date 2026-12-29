"""Deliberate-break receipts for issue #2186 named acceptance tests.

Each test replants the audit fault (equivalent to editing ``src/`` in a copy) and confirms the
named pytest node fails. Named tests are imported inside each deliberate-break test so pytest does
not collect them twice.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import durability_sweep as ds
import feedback
import local_loop as ll
import rate_incidents


@pytest.fixture
def brain(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(ds, "_run_json", lambda args, **_kw: [])
    monkeypatch.setattr(ds, "_REVIEW_REPAIR_PR", {})
    return tmp_path


@pytest.fixture
def isolated_brain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "feedback.db"
    loop_dir = tmp_path / "local-loop"
    monkeypatch.setattr(feedback, "DB_PATH", db_path)
    monkeypatch.setenv("ORCH_FEEDBACK_DB", str(db_path))
    monkeypatch.setenv("ORCH_LOCAL_RUNTIME", str(tmp_path))
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ORCH_LOCAL_LOOP_STATE", str(loop_dir))
    monkeypatch.setattr(ll, "STATE_DIR", loop_dir)
    monkeypatch.setattr(ll, "DISPATCH_LOG_DIR", tmp_path / "dispatch-logs")
    monkeypatch.setattr(rate_incidents, "HANDOFF", tmp_path)
    monkeypatch.setattr(rate_incidents, "INCIDENT_FILE", tmp_path / "rate-limit-incidents.ndjson")
    return tmp_path


def test_deliberate_break_sweep_followup_named_test_fails_when_hermetic_forced(
    brain, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fault: treat every sweep as hermetic so follow-up reads use the empty stub."""
    from test_durability_review_followup import (
        test_a_sweep_without_injected_readers_reads_follow_ups,
    )

    real = ds._injected_review_fetch

    def _force_hermetic(_review_fn, *, hermetic: bool):
        return real(_review_fn, hermetic=True)

    monkeypatch.setattr(ds, "_injected_review_fetch", _force_hermetic)
    with pytest.raises(AssertionError):
        test_a_sweep_without_injected_readers_reads_follow_ups(brain, monkeypatch)


def test_deliberate_break_healed_round_named_test_fails_without_healed_bit(
    isolated_brain, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fault: ignore CI healing when closing productive (``healed`` dropped from the predicate)."""
    from test_local_loop_unproductive_credit import (
        test_a_round_that_turns_red_checks_green_is_productive,
    )

    original = ll.Tick.close_round

    def close_round(self, st, last, pr, issue, repo, ci):
        previous = st.get("last_ci")
        original(self, st, last, pr, issue, repo, ci)
        if (
            not last.get("pushed")
            and not last.get("ticked")
            and previous in {"FAILURE", "ERROR"}
            and ci["state"] == "SUCCESS"
        ):
            last["productive"] = False

    monkeypatch.setattr(ll.Tick, "close_round", close_round)
    with pytest.raises(AssertionError):
        test_a_round_that_turns_red_checks_green_is_productive(isolated_brain)


def test_deliberate_break_head_after_named_test_fails_without_metadata_write(
    isolated_brain, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fault: close rounds without persisting ``local_loop_head_after`` on the runs row."""
    from test_local_loop_unproductive_credit import test_the_commit_a_round_ended_on_is_stored

    original = ll.Tick.close_round

    def close_round(self, st, last, pr, issue, repo, ci):
        real_rec = self.record_unproductive

        def strip_head_after(run_id, target, round_info):
            if isinstance(round_info, dict):
                round_info = {k: v for k, v in round_info.items() if k != "head_after"}
            return real_rec(run_id, target, round_info)

        self.record_unproductive = strip_head_after
        try:
            original(self, st, last, pr, issue, repo, ci)
        finally:
            self.record_unproductive = real_rec

    monkeypatch.setattr(ll.Tick, "close_round", close_round)
    with pytest.raises(AssertionError):
        test_the_commit_a_round_ended_on_is_stored(isolated_brain)


def test_deliberate_break_agy_score_borrow_named_test_fails_without_claude_copy() -> None:
    """Fault: agy seat added but Claude's learned score is not copied onto ``agy``."""
    repo = Path(__file__).resolve().parents[1]
    node = (
        "tests/test_router_choose_mode.py::"
        "test_the_second_gemini_seat_takes_the_stand_in_score_only_when_it_has_none"
    )
    script = textwrap.dedent(f"""
        import subprocess
        import sys
        from pathlib import Path

        repo = Path({str(repo)!r})
        path = repo / "src/router.py"
        text = path.read_text(encoding="utf-8")
        needle = (
            '                if learned and "agy" not in learned and "claude" in learned:\\n'
            '                    learned = {{**learned, "agy": learned["claude"]}}'
        )
        if needle not in text:
            raise SystemExit("missing agy score-borrow wiring")
        path.write_text(
            text.replace(
                needle,
                '                if learned and "agy" not in learned and "claude" in learned:\\n'
                "                    pass  # deliberate break",
                1,
            ),
            encoding="utf-8",
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", {node!r}, "-m", "not slow", "-q"],
                cwd=repo,
            )
            if proc.returncode == 0:
                raise SystemExit("named test passed with deliberate break planted")
        finally:
            path.write_text(text, encoding="utf-8")
        """)
    proc = subprocess.run([sys.executable, "-c", script], cwd=repo, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
