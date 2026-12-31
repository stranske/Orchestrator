"""Two-model read-only settlement checks and repeat deduplication for owner questions (#2110).

Covers:
- Maintenance-pass settlement checking in `ledger_reconcile.reconcile` / `check_owner_questions`
  with 24h verdict freshness and 8/week first-time check cap.
- Storing each model's verdict, evidence, and timestamp in `owner_question_checks`.
- Closing a question as `settled` ONLY when two distinct models both say `settled` and each names
  a merged PR, closed issue, commit, or recorded decision (recording the evidence in the row).
- Offering one question per normalised text (case and spacing ignored), keeping the reachable row,
  marking repeats without deleting them, and copying answers/defaults to repeat rows.
- Refusing questions with no spaces in `record_owner_question` with the same ValueError.
- Printing `N waiting, M repeats dropped, S settled, U not yet checked` in
  `owner_question_session_start` (unrun checks appear in U, never as zero settled).
- Recording whether each shown question was still open and printing the pass-number running count.
"""

from __future__ import annotations

import io
import json
import sqlite3

import pytest

import adapters
import dispatcher
import feedback
import ledger_reconcile
import rate_incidents

NOW = 1_800_000_000
DAY = 86400
TOP_LEVEL = {"CLAUDECODE": "1"}


@pytest.fixture
def brain(tmp_path, monkeypatch):
    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ORCH_OWNER_QUESTION_CHECK", "1")
    monkeypatch.setattr(adapters, "HANDOFF", tmp_path)
    monkeypatch.setattr(adapters, "LEDGER", tmp_path / "capacity-ledger.ndjson")
    monkeypatch.setattr(rate_incidents, "HANDOFF", tmp_path)
    monkeypatch.setattr(rate_incidents, "INCIDENT_FILE", tmp_path / "incidents.ndjson")
    monkeypatch.setattr(rate_incidents, "LOCK_FILE", tmp_path / "incidents.lock")
    monkeypatch.setattr(rate_incidents, "SHED_DIR", tmp_path / "shed")
    with feedback._conn():
        pass
    return db


def _insert_question(
    db,
    qid: str,
    question: str,
    *,
    default_action: str = "keep default",
    target: str | None = "stranske/Orchestrator#100",
    repo: str | None = "stranske/Orchestrator",
    ts: int = NOW - DAY,
    expires: int = NOW + 5 * DAY,
    status: str = "open",
):
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO owner_questions (question_id, ts, run_id, target, repo, question, "
        "default_action, options, expires_ts, status, answer, answered_ts, settled_evidence, "
        "duplicate_of) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            qid,
            ts,
            None,
            target,
            repo,
            question,
            default_action,
            json.dumps(["yes", "no"]),
            expires,
            status,
            None,
            None,
            None,
            None,
        ),
    )
    con.commit()
    con.close()


# --- Named acceptance tests -------------------------------------------------------------------


def test_a_question_both_models_call_settled_is_not_offered(brain):
    """When two distinct models both say `settled` with concrete evidence, the row is closed as
    `settled`, keeps its record with evidence, and is no longer offered."""
    _insert_question(
        brain,
        "q-settled",
        "Should we migrate the legacy endpoint?",
        target="stranske/Orchestrator#201",
    )
    seen_models: list[str] = []

    def checker(model: str, row: dict) -> dict:
        seen_models.append(model)
        if model == "codex":
            return {
                "verdict": "settled",
                "evidence_kind": "merged_pr",
                "evidence": "PR #1995 merged",
            }
        return {
            "verdict": "settled",
            "evidence_kind": "commit",
            "evidence": "commit c7a1dfb1 landed on main",
        }

    summary = ledger_reconcile.check_owner_questions(
        now=NOW, models=["codex", "gemini"], checker=checker
    )
    assert seen_models == ["codex", "gemini"]
    assert summary["checked"] == 1 and summary["settled"] == 1

    # Question is no longer offered, while its row and verdicts remain stored (never deleted).
    view = feedback.owner_questions_for_session(NOW)
    assert view["selected"] == []
    assert view["eligible"] == []
    assert view["settled"] == 1

    with feedback._conn() as c:
        row = c.execute(
            "SELECT status, settled_evidence FROM owner_questions WHERE question_id='q-settled'"
        ).fetchone()
    assert row is not None
    assert row[0] == "settled"
    evidence = json.loads(row[1])
    assert {e["model"] for e in evidence} == {"codex", "gemini"}
    assert {e["evidence_kind"] for e in evidence} == {"merged_pr", "commit"}

    stored = feedback.owner_question_checks_for("q-settled")
    assert len(stored) == 2
    assert {r["model"] for r in stored} == {"codex", "gemini"}
    assert all(r["checked_ts"] == NOW for r in stored)

    out = feedback.owner_question_session_start(env=TOP_LEVEL, stream=io.StringIO(""), now=NOW)
    assert "0 waiting, 0 repeats dropped, 1 settled, 0 not yet checked" in out
    assert "[q-settled]" not in out


def test_disagreement_or_a_failed_check_still_offers_the_question(brain):
    """Disagreement (one settled, one open/unclear), a model failure, vague evidence, or no
    verdict at all must leave the question eligible and offered."""
    _insert_question(
        brain,
        "q-disagree",
        "Keep strict header matching enabled?",
        target="stranske/Orchestrator#301",
        expires=NOW + 2 * DAY,
    )
    _insert_question(
        brain,
        "q-failed",
        "Enable automatic cache compaction?",
        target="stranske/Orchestrator#302",
        expires=NOW + 3 * DAY,
    )
    _insert_question(
        brain,
        "q-unclear",
        "Drop deprecated snapshot format?",
        target="stranske/Orchestrator#303",
        expires=NOW + 4 * DAY,
    )
    _insert_question(
        brain,
        "q-vague",
        "Archive old experiment fixtures?",
        target="stranske/Orchestrator#304",
        expires=NOW + 5 * DAY,
    )

    def checker(model: str, row: dict) -> dict:
        qid = row["question_id"]
        if qid == "q-disagree":
            if model == "codex":
                return {
                    "verdict": "settled",
                    "evidence_kind": "merged_pr",
                    "evidence": "PR #3010 merged",
                }
            return {"verdict": "open", "evidence": "No closing PR found"}
        if qid == "q-failed":
            if model == "codex":
                return {
                    "verdict": "settled",
                    "evidence_kind": "closed_issue",
                    "evidence": "issue #3020 closed",
                }
            raise RuntimeError("model timeout")
        if qid == "q-unclear":
            if model == "codex":
                return {
                    "verdict": "settled",
                    "evidence_kind": "recorded_decision",
                    "evidence": "owner decision 2026-12-23 in ARCHITECTURE.md",
                }
            return {"verdict": "unclear", "evidence": "could not confirm"}
        # Both say settled, but second gives vague prose with no PR/issue/commit/decision ref.
        if model == "codex":
            return {
                "verdict": "settled",
                "evidence_kind": "commit",
                "evidence": "commit 1769d98a",
            }
        return {"verdict": "settled", "evidence": "looks already handled"}

    summary = ledger_reconcile.check_owner_questions(
        now=NOW, models=["codex", "gemini"], checker=checker
    )
    assert summary["checked"] == 4
    assert summary["settled"] == 0
    assert summary["model_errors"] == 1

    view = feedback.owner_questions_for_session(NOW)
    assert [r["question_id"] for r in view["selected"]] == [
        "q-disagree",
        "q-failed",
        "q-unclear",
        "q-vague",
    ]
    assert view["settled"] == 0
    # q-failed only has 1 non-error verdict so it still counts in U (not yet checked).
    assert view["unchecked"] == 1


def test_the_same_text_under_two_scopes_is_offered_once_and_both_rows_get_the_answer(brain):
    """Normalised text (case and spacing ignored) is offered once, keeping the reachable row;
    the repeat is marked without deletion and receives the canonical answer."""
    # Unreachable folder-path row (inserted earlier, sooner expiry) + reachable repo row.
    _insert_question(
        brain,
        "q-folder",
        "Enable  CSV   export by default?",
        default_action="keep disabled",
        target="offload:/tmp/worktree-a",
        repo=None,
        expires=NOW + 2 * DAY,
        status="informational",
    )
    _insert_question(
        brain,
        "q-repo-a",
        "enable csv export by default?",
        default_action="keep enabled",
        target="stranske/RepoA#12",
        repo="stranske/RepoA",
        expires=NOW + 4 * DAY,
        status="open",
    )
    _insert_question(
        brain,
        "q-repo-b",
        "  ENABLE CSV EXPORT BY DEFAULT?  ",
        default_action="keep disabled",
        target=None,
        repo="stranske/RepoB",
        expires=NOW + 3 * DAY,
        status="open",
    )

    view = feedback.owner_questions_for_session(NOW)
    assert view["open"] == 1
    assert view["repeats_dropped"] == 2
    assert [r["question_id"] for r in view["selected"]] == ["q-repo-a"]

    # Repeat rows are kept (not deleted) and marked duplicate_of the canonical reachable row.
    with feedback._conn() as c:
        rows = dict(
            c.execute(
                "SELECT question_id, status || ':' || COALESCE(duplicate_of,'') "
                "FROM owner_questions"
            ).fetchall()
        )
    assert rows == {
        "q-repo-a": "open:",
        "q-repo-b": "duplicate:q-repo-a",
        "q-folder": "duplicate:q-repo-a",
    }

    # Answering the canonical row copies the answer to every repeat row so every asking scope gets it.
    assert feedback.answer_owner_question("q-repo-a", "enable by default") is True
    with feedback._conn() as c:
        answered = dict(
            c.execute(
                "SELECT question_id, status || ':' || COALESCE(answer,'') FROM owner_questions"
            ).fetchall()
        )
    assert answered == {
        "q-repo-a": "answered:enable by default",
        "q-repo-b": "answered:enable by default",
        "q-folder": "answered:enable by default",
    }
    assert feedback.owner_decisions_for(repo="stranske/RepoA")[0]["decision"] == "enable by default"
    assert feedback.owner_decisions_for(repo="stranske/RepoB")[0]["decision"] == "enable by default"
    assert (
        feedback.owner_decisions_for(target="offload:/tmp/worktree-a")[0]["decision"]
        == "enable by default"
    )


# --- Additional coverage for all tasks and non-goals -----------------------------------------


def test_repeat_gets_canonical_default_on_expiry(brain):
    _insert_question(
        brain,
        "q-canon",
        "Keep nightly archive rotation?",
        default_action="rotate nightly",
        target="stranske/RepoA#1",
        repo="stranske/RepoA",
        expires=NOW + DAY,
    )
    _insert_question(
        brain,
        "q-dup",
        "keep   nightly archive rotation?",
        default_action="skip rotation",
        target=None,
        repo="stranske/RepoB",
        expires=NOW + 2 * DAY,
    )
    view = feedback.owner_questions_for_session(NOW)
    assert [r["question_id"] for r in view["selected"]] == ["q-canon"]
    assert view["repeats_dropped"] == 1

    expired = feedback.expire_owner_questions(now=NOW + DAY + 10)
    assert expired == 2
    assert feedback.owner_decisions_for(repo="stranske/RepoA")[0]["decision"] == "rotate nightly"
    assert feedback.owner_decisions_for(repo="stranske/RepoB")[0]["decision"] == "rotate nightly"


def test_record_owner_question_refuses_no_space_text_with_same_value_error(brain):
    with pytest.raises(ValueError) as empty_exc:
        feedback.record_owner_question("", "keep default", repo="stranske/Repo")
    with pytest.raises(ValueError) as token_exc:
        feedback.record_owner_question("test_value", "keep default", repo="stranske/Repo")
    assert str(token_exc.value) == str(empty_exc.value)
    with pytest.raises(ValueError):
        feedback.record_owner_question("   singleword?   ", "keep default", repo="stranske/Repo")


def test_24h_ttl_and_weekly_8_first_time_check_limit(brain):
    """Questions checked within 24h are skipped; at most 8 questions a week are checked for the
    first time; re-checking an older question (>24h) does not consume a first-time slot."""
    for i in range(10):
        _insert_question(
            brain,
            f"q-{i:02d}",
            f"Should feature flag number {i} stay enabled?",
            target=f"stranske/Orchestrator#{400 + i}",
            expires=NOW + (2 + i) * DAY,
        )

    calls: list[tuple[str, str]] = []

    def settle_all(model: str, row: dict) -> dict:
        calls.append((row["question_id"], model))
        return {
            "verdict": "settled",
            "evidence_kind": "merged_pr",
            "evidence": f"PR #{4000 + int(row['question_id'].split('-')[1])} merged",
        }

    # Pass 1 checks first batch of 4 -> 4 first-time checks (all settled).
    s1 = ledger_reconcile.check_owner_questions(
        now=NOW, models=["codex", "gemini"], checker=settle_all
    )
    assert (s1["checked"], s1["settled"], s1["first_checks_in_week"]) == (4, 4, 4)

    # Pass 2 checks next batch of 4 -> 8 first-time checks (reaches weekly limit of 8).
    s2 = ledger_reconcile.check_owner_questions(
        now=NOW + 60, models=["codex", "gemini"], checker=settle_all
    )
    assert (s2["checked"], s2["settled"], s2["first_checks_in_week"]) == (4, 4, 8)

    # Pass 3 has 2 remaining open questions, both blocked by the 8/week first-time check limit.
    s3 = ledger_reconcile.check_owner_questions(
        now=NOW + 120, models=["codex", "gemini"], checker=settle_all
    )
    assert s3["checked"] == 0
    assert s3["skipped_weekly_limit"] == 2
    assert s3["skipped_reason"] == "weekly first-time check limit reached"
    # Non-goal: questions whose check has not run are NOT held back from being offered.
    assert [
        r["question_id"] for r in feedback.owner_questions_for_session(NOW + 120)["selected"]
    ] == [
        "q-08",
        "q-09",
    ]

    # Now test 24h TTL and re-checking a previously checked open question once weekly cap is full.
    _insert_question(
        brain,
        "q-recheck",
        "Keep strict schema validation enabled?",
        target="switch:ORCH_STRICT_SCHEMA",
        expires=NOW + 10 * DAY,
    )
    # Record a prior check > 24h ago (so it was already checked once before).
    feedback.record_owner_question_check(
        "q-recheck", "codex", "open", "still live", checked_ts=NOW - 2 * DAY
    )
    feedback.record_owner_question_check(
        "q-recheck", "gemini", "open", "still live", checked_ts=NOW - 2 * DAY
    )
    recheck_calls: list[str] = []

    def open_checker(model: str, row: dict) -> dict:
        recheck_calls.append(f"{row['question_id']}:{model}")
        return {"verdict": "open", "evidence": "PR still open"}

    # Even though 8 first-time checks are already used this week, q-recheck was checked before
    # and its verdict is >24h old, so it IS re-checked.
    s4 = ledger_reconcile.check_owner_questions(
        now=NOW + 180, models=["codex", "gemini"], checker=open_checker
    )
    assert s4["checked"] == 1
    assert recheck_calls == ["q-recheck:codex", "q-recheck:gemini"]

    # Immediately running again within 24h skips q-recheck because it now has a fresh verdict.
    recheck_calls.clear()
    s5 = ledger_reconcile.check_owner_questions(
        now=NOW + 3600, models=["codex", "gemini"], checker=open_checker
    )
    assert s5["checked"] == 0
    assert recheck_calls == []


def test_session_start_status_line_distinguishes_unchecked_from_zero_settled_and_never_calls_models(
    brain, monkeypatch
):
    """`owner_question_session_start` prints `N waiting, M repeats dropped, S settled, U not yet
    checked`, never runs a model, and shows unrun checks in U."""

    def forbid_model(*_a, **_k):
        raise AssertionError("session-start hook must never invoke a model")

    monkeypatch.setattr(dispatcher, "offload", forbid_model)
    monkeypatch.setattr(ledger_reconcile, "_run_owner_question_model_check", forbid_model)

    _insert_question(brain, "q-1", "Keep daily metric export?", target="stranske/Orchestrator#501")
    _insert_question(brain, "q-1-dup", "keep  daily metric export?", target="stranske/Other#501")
    _insert_question(
        brain, "q-2", "Enable strict lock warnings?", target="stranske/Orchestrator#502"
    )
    _insert_question(
        brain, "q-3", "Retire legacy fallback script?", target="stranske/Orchestrator#503"
    )
    # Settle q-3 with two models, leave q-1 and q-2 unchecked.
    feedback.record_owner_question_check(
        "q-3", "codex", "settled", "issue #503 closed", checked_ts=NOW, evaluate=False
    )
    feedback.record_owner_question_check(
        "q-3", "gemini", "settled", "PR #504 merged", checked_ts=NOW, evaluate=True
    )

    out = feedback.owner_question_session_start(
        env=TOP_LEVEL, stream=io.StringIO('{"session_id": "s-check"}'), now=NOW
    )
    assert "2 waiting, 1 repeats dropped, 1 settled, 2 not yet checked" in out
    assert "[q-3]" not in out
    assert "[q-1-dup]" not in out

    # Confirm q-1 as open with two models -> U drops from 2 to 1.
    feedback.record_owner_question_check("q-1", "codex", "open", "still open", checked_ts=NOW)
    feedback.record_owner_question_check("q-1", "gemini", "open", "still open", checked_ts=NOW)
    out2 = feedback.owner_question_session_start(
        env=TOP_LEVEL, stream=io.StringIO('{"session_id": "s-check-2"}'), now=NOW + 60
    )
    assert "2 waiting, 1 repeats dropped, 1 settled, 1 not yet checked" in out2


def test_shown_still_open_recording_and_pass_number_running_count(brain):
    """Records for each question shown whether it was still open when shown, and prints the
    running count for the pass number in `format_owner_question_funnel`."""
    for i in range(10):
        qid = f"q-pass-{i:02d}"
        _insert_question(
            brain,
            qid,
            f"Keep pass test question number {i}?",
            target=f"stranske/Orchestrator#{600 + i}",
            expires=NOW + (2 + i) * DAY,
        )
        if i < 9:
            feedback.record_owner_question_check(qid, "codex", "open", "open", checked_ts=NOW)
            feedback.record_owner_question_check(qid, "gemini", "open", "open", checked_ts=NOW)
        feedback.record_owner_question_events([qid], "surfaced", f"s-{i}", ts=NOW + i)
    # Mark the 10th question as discovered not-open (e.g. settled shortly after being shown).
    feedback.record_owner_question_shown_open("q-pass-09", False)

    pass_info = feedback.owner_question_shown_pass(NOW)
    assert pass_info["shown"] == 10
    assert pass_info["still_open"] == 9
    assert pass_info["not_open"] == 1
    assert pass_info["unchecked"] == 0
    assert pass_info["repeats_shown"] == 0
    assert pass_info["pass_ready"] is True
    assert pass_info["passed"] is True

    funnel = feedback.owner_question_funnel(NOW, now=NOW + 60)
    assert funnel["shown_pass"] == pass_info
    rendered = feedback.format_owner_question_funnel(funnel)
    assert "open-when-shown pass number: 9/10 still open when shown" in rendered
    assert "1 not open, 0 unchecked, 0 repeats" in rendered
    assert feedback.owner_question_funnel(now=NOW + 60)["shown_pass"] is None


def test_reconcile_runs_check_step_and_model_runner_enforces_read_only(brain, monkeypatch):
    """`ledger_reconcile.reconcile` runs the check step alongside expiry, skips it on dry_run,
    and `_run_owner_question_model_check` dispatches with a root read-only boundary."""
    _insert_question(
        brain,
        "q-rec",
        "Keep read-only reconcile check wired?",
        target="stranske/Orchestrator#701",
    )
    dry = ledger_reconcile.reconcile(
        adapters.LEDGER,
        dry_run=True,
        owner_question_check_models=["codex", "gemini"],
        owner_question_checker=lambda *_a: (_ for _ in ()).throw(
            AssertionError("dry_run called model")
        ),
    )
    assert dry["owner_questions_checked"]["checked"] == 0
    assert dry["owner_questions_checked"]["would_check"] == 1

    live = ledger_reconcile.reconcile(
        adapters.LEDGER,
        dry_run=False,
        owner_question_check_models=["codex", "gemini"],
        owner_question_checker=lambda model, _row: {
            "verdict": "settled",
            "evidence_kind": "closed_issue",
            "evidence": f"issue #701 closed ({model})",
        },
    )
    assert live["owner_questions_checked"]["checked"] == 1
    assert live["owner_questions_checked"]["settled"] == 1
    assert feedback.owner_questions_for_session()["selected"] == []

    # Verify the real model runner passes read-only write_boundary and mode='assess' for codex.
    captured: list[dict] = []

    def fake_offload(agent, prompt, **kwargs):
        captured.append({"agent": agent, "prompt": prompt, **kwargs})
        return {
            "exit": 0,
            "output": json.dumps(
                {
                    "verdict": "open",
                    "evidence_kind": "none",
                    "evidence": "PR still open",
                }
            ),
        }

    monkeypatch.setattr(dispatcher, "offload", fake_offload)
    res = ledger_reconcile._run_owner_question_model_check(
        "codex",
        {
            "question_id": "q-x",
            "question": "Keep feature enabled?",
            "default_action": "keep",
            "repo": "stranske/Orchestrator",
            "target": "stranske/Orchestrator#701",
            "ts": NOW,
        },
    )
    assert res == {"verdict": "open", "evidence": "PR still open", "evidence_kind": None}
    assert len(captured) == 1
    assert captured[0]["write_boundary"] == {"protect": ["/"], "allow": []}
    assert captured[0]["mode"] == "assess"
    assert "READ-ONLY" in captured[0]["prompt"]


def test_v1_brain_migrates_cleanly_to_current_schema(tmp_path, monkeypatch):
    """An existing v1 Brain (without owner_question_checks or the new columns) upgrades cleanly."""
    db = tmp_path / "legacy.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setattr(feedback, "_SCHEMA_ENSURED", set())
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE runs (run_id TEXT PRIMARY KEY, ts INTEGER, source TEXT);
        CREATE TABLE outcomes (run_id TEXT PRIMARY KEY);
        CREATE TABLE owner_questions (
          question_id TEXT PRIMARY KEY, ts INTEGER, run_id TEXT, target TEXT, repo TEXT,
          question TEXT, default_action TEXT, options TEXT,
          expires_ts INTEGER, status TEXT DEFAULT 'open',
          answer TEXT, answered_ts INTEGER
        );
        CREATE TABLE owner_question_events (
          question_id TEXT NOT NULL, event TEXT NOT NULL, session TEXT NOT NULL DEFAULT '',
          ts INTEGER NOT NULL,
          PRIMARY KEY (question_id, event, session)
        );
        PRAGMA user_version = 1;
        """)
    con.commit()
    con.close()

    with feedback._conn() as c:
        oq_cols = {r[1] for r in c.execute("PRAGMA table_info(owner_questions)").fetchall()}
        oqe_cols = {r[1] for r in c.execute("PRAGMA table_info(owner_question_events)").fetchall()}
        tables = {
            r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        ver = c.execute("PRAGMA user_version").fetchone()[0]
    assert {"settled_evidence", "duplicate_of"}.issubset(oq_cols)
    assert {"still_open", "occurrence_ts"}.issubset(oqe_cols)
    assert "owner_question_checks" in tables
    assert ver == feedback.BRAIN_SCHEMA_VERSION


def test_third_model_prior_error_does_not_block_two_healthy_models_from_settling(brain):
    """A transient error from a third model earlier in the 24h window must not block two distinct
    healthy models from settling a question (or confirming it open), while any non-error
    disagreement still blocks settlement."""
    _insert_question(
        brain,
        "q-fallback-settle",
        "Retire unused webhook bridge?",
        target="stranske/Orchestrator#801",
    )
    _insert_question(
        brain,
        "q-real-disagree",
        "Keep strict retry backoff?",
        target="stranske/Orchestrator#802",
    )
    _insert_question(
        brain,
        "q-fallback-open",
        "Keep verbose audit logging enabled?",
        target="stranske/Orchestrator#803",
    )
    # Earlier pass: gemini timed out on all three.
    for qid in ("q-fallback-settle", "q-real-disagree", "q-fallback-open"):
        feedback.record_owner_question_check(
            qid, "gemini", "error", "timeout", checked_ts=NOW - 3600, evaluate=False
        )
    # Later pass rotates to codex + claude.
    feedback.record_owner_question_check(
        "q-fallback-settle", "codex", "settled", "PR #8010 merged", checked_ts=NOW, evaluate=False
    )
    res_settle = feedback.record_owner_question_check(
        "q-fallback-settle",
        "claude",
        "settled",
        "commit 1769d98a landed",
        checked_ts=NOW,
        evaluate=True,
    )
    assert res_settle["settled"] is True

    # Real disagreement from a third non-error model still blocks settlement.
    feedback.record_owner_question_check(
        "q-real-disagree", "gemini", "open", "PR still open", checked_ts=NOW - 1800, evaluate=False
    )
    feedback.record_owner_question_check(
        "q-real-disagree", "codex", "settled", "PR #8020 merged", checked_ts=NOW, evaluate=False
    )
    res_disagree = feedback.record_owner_question_check(
        "q-real-disagree", "claude", "settled", "issue #802 closed", checked_ts=NOW, evaluate=True
    )
    assert res_disagree["settled"] is False

    # Two healthy models confirming open still sets still_open=1 despite prior third-model error.
    feedback.record_owner_question_check(
        "q-fallback-open", "codex", "open", "still live", checked_ts=NOW, evaluate=False
    )
    feedback.record_owner_question_check(
        "q-fallback-open", "claude", "open", "still live", checked_ts=NOW, evaluate=True
    )
    feedback.record_owner_question_events(["q-fallback-open"], "surfaced", "s-open", ts=NOW)
    with feedback._conn() as c:
        flag = c.execute(
            "SELECT still_open FROM owner_question_events "
            "WHERE question_id='q-fallback-open' AND event='surfaced'"
        ).fetchone()[0]
    assert flag == 1


def test_duplicate_chain_flattens_when_higher_priority_canonical_arrives(brain):
    """When a higher-priority reachable row arrives after an earlier repeat was already linked,
    the duplicate chain flattens so every asking scope receives the canonical answer."""
    _insert_question(
        brain,
        "q-folder",
        "Switch nightly digest to UTC?",
        target="offload:/tmp/worktree-z",
        repo=None,
        expires=NOW + 2 * DAY,
        status="informational",
    )
    _insert_question(
        brain,
        "q-repo-only",
        "switch nightly digest to utc?",
        target=None,
        repo="stranske/RepoA",
        expires=NOW + 4 * DAY,
        status="open",
    )
    feedback.owner_questions_for_session(NOW)
    # Now a higher-priority work-item-targeted row arrives for the same question text.
    _insert_question(
        brain,
        "q-work-item",
        "  SWITCH NIGHTLY DIGEST TO UTC? ",
        target="stranske/RepoB#42",
        repo="stranske/RepoB",
        expires=NOW + 5 * DAY,
        status="open",
    )
    view = feedback.owner_questions_for_session(NOW)
    assert [r["question_id"] for r in view["selected"]] == ["q-work-item"]
    assert feedback.answer_owner_question("q-work-item", "use UTC everywhere") is True
    with feedback._conn() as c:
        rows = dict(
            c.execute(
                "SELECT question_id, status || ':' || COALESCE(answer,'') FROM owner_questions"
            ).fetchall()
        )
    assert rows == {
        "q-work-item": "answered:use UTC everywhere",
        "q-repo-only": "answered:use UTC everywhere",
        "q-folder": "answered:use UTC everywhere",
    }


@pytest.mark.parametrize("open_count", [8, 9])
def test_shown_pass_uses_first_ten_after_activation(brain, open_count):
    for i in range(12):
        qid = f"q-trial-{i:02d}"
        _insert_question(
            brain,
            qid,
            f"Keep trial question number {i}?",
            target=f"stranske/Orchestrator#{900 + i}",
            expires=NOW + 5 * DAY,
        )
    feedback.record_owner_question_events(["q-trial-00"], "surfaced", "before", ts=NOW - 1)
    feedback.record_owner_question_shown_open("q-trial-00", False)

    # Reverse the IDs within a single batch so lexical order differs from display order.
    batch = [f"q-trial-{i:02d}" for i in range(11, 0, -1)]
    feedback.record_owner_question_events(batch[:9], "surfaced", "first", ts=NOW)
    for qid in batch[:open_count]:
        feedback.record_owner_question_shown_open(qid, True)
    pending = feedback.owner_question_shown_pass(NOW)
    assert pending["shown"] == 9
    assert pending["pass_ready"] is pending["passed"] is False

    feedback.record_owner_question_events(batch[9:], "surfaced", "second", ts=NOW + 1)
    feedback.record_owner_question_shown_open(batch[10], True)
    feedback.record_owner_question_events([batch[0]], "surfaced", "repeat", ts=NOW + 2)
    feedback.record_owner_question_shown_open(batch[0], False, session="repeat")

    info = feedback.owner_question_shown_pass(NOW)
    assert info["shown"] == 10
    assert info["still_open"] == open_count
    assert info["unchecked"] == 10 - open_count
    assert info["repeats_shown"] == 0
    assert info["pass_ready"] is info["passed"] is (open_count == 9)

    # An unknown can leave the result pending, while confirmed closure can make it fail.
    if open_count == 8:
        feedback.record_owner_question_shown_open(batch[8], False)
        feedback.record_owner_question_shown_open(batch[9], False)
        info = feedback.owner_question_shown_pass(NOW)
        assert info["pass_ready"] is True
        assert info["passed"] is False


@pytest.mark.parametrize("repeat_id", ["q-original", "q-other-scope"])
def test_shown_pass_counts_every_repeat_within_first_ten(brain, repeat_id):
    for i in range(9):
        qid = "q-original" if i == 0 else f"q-trial-{i}"
        _insert_question(brain, qid, f"Keep option {i}?", target=f"stranske/Orchestrator#{900+i}")
        feedback.record_owner_question_events([qid], "surfaced", "first", ts=NOW + i)
        feedback.record_owner_question_shown_open(qid, True)
    _insert_question(
        brain, "q-other-scope", "  KEEP   option 0? ", target="stranske/Orchestrator#950"
    )
    feedback.record_owner_question_events([repeat_id], "surfaced", "second", ts=NOW + 9)
    feedback.record_owner_question_shown_open(repeat_id, True, session="second")

    info = feedback.owner_question_shown_pass(NOW)
    assert info["shown"] == info["still_open"] == 10
    assert info["repeats_shown"] == 1
    assert info["pass_ready"] is True
    assert info["passed"] is False


def test_vague_recorded_decision_and_numeric_run_id_do_not_count_as_settlement_evidence(brain):
    """Vague prose claiming 'already decided' without a ref, negative phrasing, or a bare numeric
    run ID must not satisfy concrete settlement evidence."""
    assert (
        feedback.classify_settlement_evidence(
            "this was already decided earlier", "recorded_decision"
        )
        is None
    )
    assert (
        feedback.classify_settlement_evidence(
            "owner decision 2026-12-23 is still undecided", "recorded_decision"
        )
        is None
    )
    assert feedback.classify_settlement_evidence("CI run 51815044688 landed", "commit") is None
    assert (
        feedback.classify_settlement_evidence(
            "owner decision 2026-12-23 in ARCHITECTURE.md", "recorded_decision"
        )
        == "recorded_decision"
    )
    assert feedback.classify_settlement_evidence("commit 1769d98a landed", "commit") == "commit"


def test_unchecked_informational_waiting_question_shows_in_u_and_summary_prints_check_status(
    brain, capsys
):
    """An unchecked informational waiting question must appear in U (not yet checked), and
    `ledger_reconcile._print_summary` prints the owner-question check status line."""
    _insert_question(
        brain,
        "q-info-only",
        "Keep diagnostic folder snapshots?",
        target="offload:/tmp/scratch",
        repo=None,
        status="informational",
    )
    view = feedback.owner_questions_for_session(NOW)
    assert view["open"] == 1
    assert view["unchecked"] == 1
    out = feedback.owner_question_session_start(env=TOP_LEVEL, stream=io.StringIO(""), now=NOW)
    assert "1 waiting, 0 repeats dropped, 0 settled, 1 not yet checked" in out

    summary = ledger_reconcile.reconcile(adapters.LEDGER, dry_run=True)
    ledger_reconcile._print_summary(summary, as_json=False)
    printed = capsys.readouterr().out
    assert "owner questions check: checked 0, settled 0, first-time 0/8" in printed


def test_answering_canonical_with_repeats_counts_as_one_weekly_ask_and_covers_unmarked_repeats(
    brain,
):
    """Answering a question that has repeat rows must count as 1 weekly ask (never N), and must
    also close an unmarked repeat with the same normalised text (e.g. after a locked-Brain read)."""
    import time as _time

    now = int(_time.time())
    _insert_question(
        brain,
        "q-ask-a",
        "Keep strict webhook signature checks?",
        target="stranske/RepoA#10",
        repo="stranske/RepoA",
        ts=now - DAY,
        expires=now + 5 * DAY,
    )
    _insert_question(
        brain,
        "q-ask-b",
        "  keep   strict webhook signature checks? ",
        target="stranske/RepoB#10",
        repo="stranske/RepoB",
        ts=now - DAY,
        expires=now + 5 * DAY,
    )
    _insert_question(
        brain,
        "q-ask-c",
        "KEEP STRICT WEBHOOK SIGNATURE CHECKS?",
        target="offload:/tmp/worktree-ask",
        repo=None,
        ts=now - DAY,
        expires=now + 5 * DAY,
        status="informational",
    )
    # Simulate a locked Brain: repeats were collapsed in memory but NOT marked in the DB yet.
    view_ro = feedback.owner_questions_for_session(now, mark_repeats=False)
    assert [r["question_id"] for r in view_ro["selected"]] == ["q-ask-a"]

    # Owner answers q-ask-a; all three rows get the answer and the weekly budget uses only 1 ask.
    assert feedback.answer_owner_question("q-ask-a", "keep strict checks") is True
    after = feedback.owner_questions_for_session(now + 60)
    assert after["selected"] == []
    assert after["asks"] == 1
    assert feedback.owner_decisions_for(repo="stranske/RepoB")[0]["decision"] == (
        "keep strict checks"
    )
    assert feedback.owner_decisions_for(target="offload:/tmp/worktree-ask")[0]["decision"] == (
        "keep strict checks"
    )


def test_concurrent_repeat_of_deferred_or_settled_is_dropped_while_later_repo_stays_open(brain):
    """A concurrent repeat waiting alongside an already-deferred or settling question is dropped
    without being re-offered, while a later open question in another repo after settlement stays
    open and eligible."""
    # Case 1: deferred question (still live/non-expired) + concurrent higher-priority repeat.
    _insert_question(
        brain,
        "q-def-orig",
        "Rotate legacy audit logs weekly?",
        target=None,
        repo="stranske/RepoA",
        expires=NOW + 4 * DAY,
    )
    assert feedback.record_owner_question_events(["q-def-orig"], "deferred", ts=NOW) == 1
    _insert_question(
        brain,
        "q-def-repeat",
        "rotate  legacy audit logs weekly?",
        target="switch:ORCH_AUDIT_ROTATE",
        repo="stranske/Orchestrator",
        expires=NOW + 5 * DAY,
    )
    view = feedback.owner_questions_for_session(NOW + 60)
    assert view["selected"] == []
    assert view["eligible"] == []
    assert view["repeats_dropped"] == 1

    # Case 2: concurrent repeat waiting when q-set-orig settles is also closed as settled and
    # counted in repeats_dropped; a later question under another repo is NOT auto-settled.
    _insert_question(
        brain,
        "q-set-orig",
        "Drop deprecated v1 metrics table?",
        target="stranske/Orchestrator#950",
        expires=NOW + 5 * DAY,
    )
    _insert_question(
        brain,
        "q-set-concurrent",
        "  DROP DEPRECATED V1 METRICS TABLE? ",
        target="stranske/Orchestrator#951",
        repo="stranske/Orchestrator",
        expires=NOW + 5 * DAY,
    )
    feedback.record_owner_question_check(
        "q-set-orig", "codex", "settled", "PR #951 merged", checked_ts=NOW, evaluate=False
    )
    feedback.record_owner_question_check(
        "q-set-orig", "gemini", "settled", "commit 1769d98a landed", checked_ts=NOW, evaluate=True
    )
    _insert_question(
        brain,
        "q-set-later-other",
        "  DROP DEPRECATED V1 METRICS TABLE? ",
        target="stranske/Other#950",
        repo="stranske/Other",
        ts=NOW + 60,
        expires=NOW + 5 * DAY,
    )
    view2 = feedback.owner_questions_for_session(NOW + 120)
    assert [r["question_id"] for r in view2["selected"]] == ["q-set-later-other"]
    assert view2["settled"] == 1
    # 1 deferred repeat + 1 concurrent settled repeat = 2 repeats dropped.
    assert view2["repeats_dropped"] == 2
    with feedback._conn() as c:
        conc_row = c.execute(
            "SELECT status, duplicate_of, settled_evidence FROM owner_questions "
            "WHERE question_id='q-set-concurrent'"
        ).fetchone()
        later_row = c.execute(
            "SELECT status, duplicate_of, settled_evidence FROM owner_questions "
            "WHERE question_id='q-set-later-other'"
        ).fetchone()
    assert conc_row is not None
    assert conc_row[0] == "settled"
    assert conc_row[1] == "q-set-orig"
    assert "PR #951 merged" in str(conc_row[2])
    assert later_row == ("open", None, None)


def test_queued_surfaced_event_flushed_after_answer_retains_still_open_when_shown(brain):
    """When a Brain lock queues a `surfaced` event and the owner answers the question before the
    queue flushes, flushing at the original shown timestamp must still record `still_open=1`."""
    _insert_question(
        brain,
        "q-queued-open",
        "Enable nightly schema vacuum?",
        target="stranske/Orchestrator#960",
        expires=NOW + 5 * DAY,
    )
    feedback.record_owner_question_check(
        "q-queued-open", "codex", "open", "still open", checked_ts=NOW - 300, evaluate=False
    )
    feedback.record_owner_question_check(
        "q-queued-open", "gemini", "open", "still open", checked_ts=NOW - 300, evaluate=True
    )
    # Queue a surfaced event at NOW (simulating a locked Brain when the question was shown).
    assert feedback._queue_owner_question_events(["q-queued-open"], "surfaced", "s-locked", NOW)
    # Owner answers the question AFTER it was shown (at NOW + 120).
    with feedback._conn() as c:
        c.execute(
            "UPDATE owner_questions SET status='answered', answer='yes', answered_ts=? "
            "WHERE question_id='q-queued-open'",
            (NOW + 120,),
        )
    # Flush runs later: at NOW the question was open and verified open by two models.
    assert feedback.flush_owner_question_pending_events() == 1
    with feedback._conn() as c:
        flag = c.execute(
            "SELECT still_open FROM owner_question_events "
            "WHERE question_id='q-queued-open' AND event='surfaced' AND session='s-locked'"
        ).fetchone()[0]
    assert flag == 1


def test_format_owner_question_status_line_legacy_snapshot_counts_all_waiting_as_unchecked():
    """A legacy snapshot lacking `unchecked` must count all waiting questions in U."""
    line = feedback.format_owner_question_status_line(
        {"open": 5, "eligible": [{"question_id": "q-1"}], "repeats_dropped": 0, "settled": 0}
    )
    assert line == "5 waiting, 0 repeats dropped, 0 settled, 5 not yet checked"


def test_verdict_parser_handles_braces_in_evidence_and_cursor_uses_diff_review_boundary(
    brain, monkeypatch
):
    """Unbalanced braces inside JSON evidence strings must parse cleanly, and cursor checks must
    use `partitioned_review.diff_review_boundary('cursor')` rather than root protect `/`."""
    import partitioned_review

    raw = (
        'Note: checked repo.\n{"verdict": "settled", "evidence_kind": "commit", '
        '"evidence": "commit 1769d98a removed stray } in parser"}\nDone.'
    )
    parsed = ledger_reconcile._parse_owner_question_verdict(raw)
    assert parsed == {
        "verdict": "settled",
        "evidence_kind": "commit",
        "evidence": "commit 1769d98a removed stray } in parser",
    }

    captured: list[dict] = []

    def fake_offload(agent, prompt, **kwargs):
        captured.append({"agent": agent, "prompt": prompt, **kwargs})
        return {"exit": 0, "output": raw}

    monkeypatch.setattr(dispatcher, "offload", fake_offload)
    res = ledger_reconcile._run_owner_question_model_check(
        "cursor",
        {
            "question_id": "q-cursor",
            "question": "Keep legacy parser fallback?",
            "default_action": "keep",
            "repo": "stranske/Orchestrator",
            "target": "stranske/Orchestrator#710",
            "ts": NOW,
        },
    )
    assert res == parsed
    assert len(captured) == 1
    assert captured[0]["write_boundary"] == partitioned_review.diff_review_boundary("cursor")
    assert captured[0]["write_boundary"]["protect"] != ["/"]


def test_partial_model_failure_avoids_retry_storm_skips_fresh_model_and_falls_back(
    brain, monkeypatch
):
    """A failing second model must not trigger a 15-minute retry storm or re-invoke an already
    fresh model; automatic candidate selection falls back to a third available model."""
    _insert_question(
        brain,
        "q-retry",
        "Keep strict retry throttling enabled?",
        target="stranske/Orchestrator#970",
    )
    calls: list[str] = []
    fail_gemini = {"flag": True}

    def explicit_checker(model: str, _row: dict) -> dict:
        calls.append(model)
        if model == "codex":
            return {
                "verdict": "settled",
                "evidence_kind": "merged_pr",
                "evidence": "PR #9701 merged",
            }
        if fail_gemini["flag"]:
            raise RuntimeError("transient timeout")
        return {
            "verdict": "settled",
            "evidence_kind": "commit",
            "evidence": "commit 1769d98a landed",
        }

    # Pass 1: codex succeeds, gemini fails -> question stays open.
    s1 = ledger_reconcile.check_owner_questions(
        now=NOW, models=["codex", "gemini"], checker=explicit_checker
    )
    assert calls == ["codex", "gemini"]
    assert s1["checked"] == 1 and s1["settled"] == 0 and s1["model_errors"] == 1

    # Pass 2 (15 min later, inside 1h error cooldown): neither codex nor gemini is re-called.
    calls.clear()
    s2 = ledger_reconcile.check_owner_questions(
        now=NOW + 900, models=["codex", "gemini"], checker=explicit_checker
    )
    assert calls == []
    assert s2["checked"] == 0 and s2["skipped_error_cooldown"] == 1

    # Pass 3 (after 1h cooldown): codex is STILL skipped (fresh within 24h), only gemini retries.
    fail_gemini["flag"] = False
    s3 = ledger_reconcile.check_owner_questions(
        now=NOW + ledger_reconcile.OWNER_QUESTION_ERROR_RETRY_COOLDOWN_S + 60,
        models=["codex", "gemini"],
        checker=explicit_checker,
    )
    assert calls == ["gemini"]
    assert s3["checked"] == 1 and s3["settled"] == 1
    assert feedback.owner_questions_for_session(NOW + 4000)["selected"] == []

    # Part 2: automatic candidate selection (`models=None`) falls back to 3rd available model.
    _insert_question(
        brain,
        "q-fallback3",
        "Archive deprecated sync helper?",
        target="stranske/Orchestrator#971",
    )
    monkeypatch.setattr(
        ledger_reconcile,
        "_owner_question_candidate_models",
        lambda m=None: ["codex", "gemini", "claude"] if m is None else list(m),
    )
    fb_calls: list[str] = []

    def fallback_checker(model: str, _row: dict) -> dict:
        fb_calls.append(model)
        if model == "gemini":
            raise RuntimeError("gemini quota exhausted")
        return {
            "verdict": "settled",
            "evidence_kind": "closed_issue",
            "evidence": f"issue #971 closed ({model})",
        }

    s4 = ledger_reconcile.check_owner_questions(now=NOW + 5000, checker=fallback_checker)
    assert fb_calls == ["codex", "gemini", "claude"]
    assert s4["checked"] == 1 and s4["settled"] == 1 and s4["model_errors"] == 1


def test_settling_question_closes_unmarked_peer_without_auto_settling_later_repo(brain):
    """Evaluating settlement closes unmarked concurrent peers with identical normalised text,
    while a later question arriving for another repo after settlement stays open and eligible."""
    _insert_question(
        brain,
        "q-set-a",
        "Drop legacy CSV parser?",
        target="stranske/RepoA#1",
        repo="stranske/RepoA",
        expires=NOW + DAY,
    )
    _insert_question(
        brain,
        "q-set-b",
        "  drop   legacy csv parser? ",
        target="stranske/RepoB#1",
        repo="stranske/RepoB",
        expires=NOW + 5 * DAY,
    )
    # Settle q-set-a directly without having called owner_questions_for_session first.
    feedback.record_owner_question_check(
        "q-set-a", "codex", "settled", "PR #9801 merged", checked_ts=NOW, evaluate=False
    )
    res = feedback.record_owner_question_check(
        "q-set-a", "gemini", "settled", "commit 1769d98a landed", checked_ts=NOW, evaluate=True
    )
    assert res["settled"] is True
    with feedback._conn() as c:
        b_row = c.execute(
            "SELECT status, duplicate_of, settled_evidence FROM owner_questions "
            "WHERE question_id='q-set-b'"
        ).fetchone()
    assert b_row is not None
    assert b_row[0] == "settled"
    assert b_row[1] == "q-set-a"
    assert "PR #9801 merged" in str(b_row[2])

    # After q-set-a settles and expires, a new open question arrives under RepoC: it must stay open.
    later = NOW + 2 * DAY
    _insert_question(
        brain,
        "q-set-c",
        "DROP LEGACY CSV PARSER?",
        target="stranske/RepoC#1",
        repo="stranske/RepoC",
        ts=later - 60,
        expires=later + 5 * DAY,
    )
    view = feedback.owner_questions_for_session(later)
    assert [r["question_id"] for r in view["selected"]] == ["q-set-c"]
    assert [r["question_id"] for r in view["eligible"]] == ["q-set-c"]
    with feedback._conn() as c:
        c_row = c.execute(
            "SELECT status, duplicate_of FROM owner_questions WHERE question_id='q-set-c'"
        ).fetchone()
    assert c_row == ("open", None)


def test_session_start_retains_fresh_snapshot_after_marking_repeats(brain, monkeypatch):
    """When `owner_question_session_start` marks repeats, it must keep its newly-saved post-dedup
    snapshot intact so a subsequent Brain lock serves the snapshot instead of printing unreadable.
    """
    monkeypatch.setattr(feedback, "OWNER_QUESTION_HOOK_READ_TIMEOUT_S", 0.1)
    _insert_question(
        brain,
        "q-snap-a",
        "Enable strict lock diagnostics?",
        target="stranske/RepoA#55",
        repo="stranske/RepoA",
        expires=NOW + 3 * DAY,
    )
    _insert_question(
        brain,
        "q-snap-dup",
        "enable  strict lock diagnostics?",
        target="offload:/tmp/snap-wt",
        repo=None,
        expires=NOW + 3 * DAY,
        status="informational",
    )
    out1 = feedback.owner_question_session_start(
        env=TOP_LEVEL, stream=io.StringIO('{"session_id": "s-snap-1"}'), now=NOW
    )
    assert "[q-snap-a]" in out1
    assert "1 waiting, 1 repeats dropped" in out1

    holder = sqlite3.connect(brain, timeout=0, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        out2 = feedback.owner_question_session_start(
            env=TOP_LEVEL, stream=io.StringIO('{"session_id": "s-snap-2"}'), now=NOW + 60
        )
    finally:
        holder.rollback()
        holder.close()
    assert "[q-snap-a]" in out2
    assert "unreadable" not in out2
    assert "Brain was busy" in out2


def test_concurrent_repeat_link_inherits_canonical_answer_without_extra_weekly_ask(brain):
    """When two rows are waiting concurrently and linked via `owner_questions_for_session`, if the
    canonical row is answered before `mark_owner_question_repeats` runs, marking the concurrent
    link propagates the owner's answer without consuming a second weekly ask."""
    _insert_question(
        brain,
        "q-ans-orig",
        "Keep strict JSON schema checks enabled?",
        target="stranske/RepoA#11",
        repo="stranske/RepoA",
        ts=NOW - 2 * DAY,
        expires=NOW + 4 * DAY,
    )
    _insert_question(
        brain,
        "q-ans-peer",
        "  keep  strict json schema checks enabled? ",
        target="stranske/RepoB#11",
        repo="stranske/RepoB",
        ts=NOW - 60,
        expires=NOW + 5 * DAY,
    )

    view_ro = feedback.owner_questions_for_session(NOW, mark_repeats=False)
    assert [r["question_id"] for r in view_ro["selected"]] == ["q-ans-orig"]
    assert view_ro["repeat_links"] == [("q-ans-peer", "q-ans-orig")]

    # Canonical is answered before mark_owner_question_repeats writes the concurrent link.
    with feedback._conn() as c:
        c.execute(
            "UPDATE owner_questions SET status='answered', answer='keep strict', answered_ts=? "
            "WHERE question_id='q-ans-orig'",
            (NOW - 30,),
        )
    assert feedback.mark_owner_question_repeats(view_ro["repeat_links"]) == 1

    with feedback._conn() as c:
        row = c.execute(
            "SELECT status, answer, answered_ts, duplicate_of "
            "FROM owner_questions WHERE question_id='q-ans-peer'"
        ).fetchone()
    assert row == ("answered", "keep strict", NOW - 30, "q-ans-orig")
    assert feedback.owner_decisions_for(repo="stranske/RepoB")[0]["decision"] == "keep strict"

    # Follow-up read reports 1 weekly ask (inherited concurrent answer adds no second ask).
    view2 = feedback.owner_questions_for_session(NOW + 60)
    assert view2["selected"] == []
    assert view2["asks"] == 1


def test_already_surfaced_or_checked_canonical_is_not_demoted_by_late_repeat(brain):
    """Once a reachable row has been shown to the owner (or checked), a later higher-priority
    repeat must not replace it as canonical or orphan its existing checks."""
    _insert_question(
        brain,
        "q-shown",
        "Enable nightly backup compression?",
        target=None,
        repo="stranske/RepoA",
        expires=NOW + 4 * DAY,
    )
    feedback.record_owner_question_check("q-shown", "codex", "open", "still open", checked_ts=NOW)
    feedback.record_owner_question_check("q-shown", "gemini", "open", "still open", checked_ts=NOW)
    out1 = feedback.owner_question_session_start(
        env=TOP_LEVEL, stream=io.StringIO('{"session_id": "s-first"}'), now=NOW
    )
    assert "[q-shown]" in out1

    # Higher-priority work-item repeat arrives before the owner answers.
    _insert_question(
        brain,
        "q-shown-late",
        "  ENABLE NIGHTLY BACKUP COMPRESSION? ",
        target="stranske/RepoB#99",
        repo="stranske/RepoB",
        expires=NOW + 5 * DAY,
    )
    out2 = feedback.owner_question_session_start(
        env=TOP_LEVEL, stream=io.StringIO('{"session_id": "s-second"}'), now=NOW + 60
    )
    assert "[q-shown]" in out2
    assert "[q-shown-late]" not in out2
    assert "1 waiting, 1 repeats dropped, 0 settled, 0 not yet checked" in out2
    # Both sessions displayed the canonical question, which is a repeat in the trial.
    assert feedback.owner_question_shown_pass(NOW)["repeats_shown"] == 1

    # A checked-but-not-yet-surfaced reachable row also stays canonical over an unchecked repeat.
    _insert_question(
        brain,
        "q-checked",
        "Keep strict telemetry redaction?",
        target=None,
        repo="stranske/RepoC",
        expires=NOW + 4 * DAY,
    )
    feedback.record_owner_question_check("q-checked", "codex", "open", "still live", checked_ts=NOW)
    feedback.record_owner_question_check(
        "q-checked", "gemini", "open", "still live", checked_ts=NOW
    )
    _insert_question(
        brain,
        "q-checked-late",
        "keep  strict telemetry redaction?",
        target="stranske/RepoD#100",
        repo="stranske/RepoD",
        expires=NOW + 5 * DAY,
    )
    view = feedback.owner_questions_for_session(NOW + 120)
    assert [r["question_id"] for r in view["selected"]] == ["q-checked", "q-shown"]
    assert view["unchecked"] == 0


def test_answering_or_deferring_a_duplicate_id_routes_to_canonical_and_updates_all_rows(brain):
    """If an owner answers or defers a repeat ID (e.g. from an earlier snapshot), the action
    routes to its open canonical row so neither the decision nor the deferral is lost."""
    import time as _time

    now = int(_time.time())
    _insert_question(
        brain,
        "q-route-dup",
        "Keep strict retry jitter enabled?",
        target=None,
        repo="stranske/RepoA",
        ts=now - DAY,
        expires=now + 4 * DAY,
    )
    _insert_question(
        brain,
        "q-route-canon",
        "keep  strict retry jitter enabled?",
        target="stranske/RepoB#22",
        repo="stranske/RepoB",
        ts=now - DAY,
        expires=now + 5 * DAY,
    )
    view = feedback.owner_questions_for_session(now)
    assert [r["question_id"] for r in view["selected"]] == ["q-route-canon"]

    # Answering the duplicate ID updates canonical + duplicate and uses 1 weekly ask.
    assert feedback.answer_owner_question("q-route-dup", "keep jitter") is True
    with feedback._conn() as c:
        rows = dict(
            c.execute(
                "SELECT question_id, status || ':' || COALESCE(answer,'') "
                "FROM owner_questions WHERE question_id IN ('q-route-canon','q-route-dup')"
            ).fetchall()
        )
    assert rows == {
        "q-route-canon": "answered:keep jitter",
        "q-route-dup": "answered:keep jitter",
    }
    assert feedback.owner_questions_for_session(now + 60)["asks"] == 1

    # Deferring a duplicate ID defers its canonical parent so the question is no longer offered.
    _insert_question(
        brain,
        "q-def-dup",
        "Rotate local cache snapshots weekly?",
        target=None,
        repo="stranske/RepoC",
        ts=now - DAY,
        expires=now + 4 * DAY,
    )
    _insert_question(
        brain,
        "q-def-canon",
        "rotate  local cache snapshots weekly?",
        target="stranske/RepoD#23",
        repo="stranske/RepoD",
        ts=now - DAY,
        expires=now + 5 * DAY,
    )
    assert [
        r["question_id"] for r in feedback.owner_questions_for_session(now + 60)["selected"]
    ] == ["q-def-canon"]
    assert feedback.record_owner_question_events(["q-def-dup"], "deferred", ts=now + 120) == 1
    assert feedback.owner_questions_for_session(now + 180)["selected"] == []


def test_classify_settlement_evidence_rejects_contradicting_and_absent_prose():
    """Contradicting or absent-evidence prose must never qualify as concrete settlement evidence."""
    assert (
        feedback.classify_settlement_evidence("PR #1234 closed without merging", "merged_pr")
        is None
    )
    assert feedback.classify_settlement_evidence("PR #1234 closed unmerged") is None
    assert feedback.classify_settlement_evidence("PR #1234 is open", "merged_pr") is None
    assert feedback.classify_settlement_evidence("issue #1234 is open", "closed_issue") is None
    assert feedback.classify_settlement_evidence("no commit 1769d98a found", "commit") is None
    assert (
        feedback.classify_settlement_evidence(
            "checked ARCHITECTURE.md, nothing found", "recorded_decision"
        )
        is None
    )
    assert (
        feedback.classify_settlement_evidence("checked src/feedback.py", "recorded_decision")
        is None
    )
    assert feedback.classify_settlement_evidence("PR #1234 merged", "merged_pr") == "merged_pr"
    assert (
        feedback.classify_settlement_evidence("2026-12-23 ARCHITECTURE.md", "recorded_decision")
        == "recorded_decision"
    )


def test_cross_repo_late_open_question_not_answered_by_prior_repo_answer(brain):
    """An earlier answered question for RepoA must not auto-answer or hide a later open question
    with the same normalised text for RepoB."""
    _insert_question(
        brain,
        "q-repo-a-answered",
        "Keep strict JSON schema checks enabled?",
        target="stranske/RepoA#11",
        repo="stranske/RepoA",
        ts=NOW - 2 * DAY,
        expires=NOW + 5 * DAY,
    )
    with feedback._conn() as c:
        c.execute(
            "UPDATE owner_questions SET status='answered', answer='keep strict', answered_ts=? "
            "WHERE question_id='q-repo-a-answered'",
            (NOW - 3600,),
        )
    _insert_question(
        brain,
        "q-repo-b-open",
        "  keep  strict json schema checks enabled? ",
        target="stranske/RepoB#11",
        repo="stranske/RepoB",
        ts=NOW - 60,
        expires=NOW + 5 * DAY,
    )

    view = feedback.owner_questions_for_session(NOW)
    assert [r["question_id"] for r in view["selected"]] == ["q-repo-b-open"]
    assert [r["question_id"] for r in view["eligible"]] == ["q-repo-b-open"]
    assert view["open"] == 1
    assert view["repeats_dropped"] == 0

    with feedback._conn() as c:
        row = c.execute(
            "SELECT status, answer, answered_ts, duplicate_of "
            "FROM owner_questions WHERE question_id='q-repo-b-open'"
        ).fetchone()
    assert row == ("open", None, None, None)
    assert feedback.owner_decisions_for(repo="stranske/RepoB") == []
    assert feedback.owner_decisions_for(repo="stranske/RepoA")[0]["decision"] == "keep strict"


def test_record_owner_question_allows_cross_scope_reask_after_settlement_and_preserves_same_scope_dedupe(
    brain,
):
    """A settled question under RepoA still dedupes same-scope re-asks in RepoA, while
    `record_owner_question` and `owner_questions_for_session` allow identical text to be asked and
    offered under RepoB or another target scope."""
    q_a = feedback.record_owner_question(
        "Enable nightly backup compression?",
        "keep disabled",
        repo="stranske/RepoA",
        target="stranske/RepoA#5",
        expires_days=7,
    )
    assert q_a["deduped"] is False
    feedback.record_owner_question_check(
        q_a["question_id"], "codex", "settled", "PR #501 merged", evaluate=False
    )
    res = feedback.record_owner_question_check(
        q_a["question_id"], "gemini", "settled", "commit 1769d98a landed", evaluate=True
    )
    assert res["settled"] is True

    # Same-scope re-ask in RepoA stays deduped.
    q_a_again = feedback.record_owner_question(
        "Enable nightly backup compression?",
        "keep disabled",
        repo="stranske/RepoA",
        target="stranske/RepoA#5",
        expires_days=7,
    )
    assert q_a_again == {"question_id": q_a["question_id"], "status": "settled", "deduped": True}

    # Cross-repo re-ask in RepoB succeeds and is offered normally.
    q_b = feedback.record_owner_question(
        "Enable nightly backup compression?",
        "keep disabled",
        repo="stranske/RepoB",
        target="stranske/RepoB#9",
        expires_days=7,
    )
    assert q_b["deduped"] is False
    assert q_b["status"] == "open"
    assert q_b["question_id"] != q_a["question_id"]

    # Cross-target re-ask without repo also succeeds independently of a prior settled target.
    q_t1 = feedback.record_owner_question(
        "Archive old telemetry snapshots?",
        "keep",
        target="stranske/A#5",
        expires_days=7,
    )
    feedback.record_owner_question_check(
        q_t1["question_id"], "codex", "settled", "issue #5 closed", evaluate=False
    )
    feedback.record_owner_question_check(
        q_t1["question_id"], "gemini", "settled", "PR #6 merged", evaluate=True
    )
    q_t2 = feedback.record_owner_question(
        "Archive old telemetry snapshots?",
        "keep",
        target="stranske/B#9",
        expires_days=7,
    )
    assert q_t2["deduped"] is False
    assert q_t2["status"] == "open"

    view = feedback.owner_questions_for_session()
    selected_ids = {r["question_id"] for r in view["selected"]}
    assert {q_b["question_id"], q_t2["question_id"]}.issubset(selected_ids)
    assert q_a["question_id"] not in selected_ids
    assert q_t1["question_id"] not in selected_ids


def test_record_owner_question_cross_scope_after_answer_expiry_and_capability_attach(
    brain, tmp_path
):
    """End-to-end `record_owner_question` contract:
    1. Answering a question for RepoA does not block or auto-answer a later identical question for
       RepoB, nor inject RepoA's owner decision into `owner_decisions_for(repo='stranske/B')`.
    2. An `expired_default` row in the same scope can still be re-asked per docstring.
    3. Settling a question in one scope does not prevent another target scope from recording an
       `open` question and attaching it via `capabilities.attach_owner_question`.
    """
    import capabilities

    q_a = feedback.record_owner_question(
        "Should this PR be merged now?",
        "hold merge",
        repo="stranske/A",
        target="stranske/A#5",
        expires_days=7,
    )
    assert q_a["deduped"] is False
    assert feedback.answer_owner_question(q_a["question_id"], "no, revert it") is True

    q_b = feedback.record_owner_question(
        "Should this PR be merged now?",
        "hold merge",
        repo="stranske/B",
        target="stranske/B#9",
        expires_days=7,
    )
    assert q_b["deduped"] is False
    assert q_b["status"] == "open"
    assert q_b["question_id"] != q_a["question_id"]

    view = feedback.owner_questions_for_session()
    assert [r["question_id"] for r in view["selected"]] == [q_b["question_id"]]
    assert feedback.owner_decisions_for(repo="stranske/B") == []
    assert feedback.owner_decisions_for(repo="stranske/A")[0]["decision"] == "no, revert it"

    # Same-scope re-ask after expiry succeeds.
    q_exp = feedback.record_owner_question(
        "Re-enable strict lint cache?",
        "keep disabled",
        repo="stranske/A",
        expires_days=-1,
    )
    assert q_exp["deduped"] is False
    assert feedback.expire_owner_questions() >= 1
    q_reasked = feedback.record_owner_question(
        "Re-enable strict lint cache?",
        "keep disabled",
        repo="stranske/A",
        expires_days=7,
    )
    assert q_reasked == {"question_id": q_exp["question_id"], "status": "open", "deduped": False}

    # Cross-scope re-ask after settlement stays `open` and attaches cleanly to a capability record.
    q_cap_a = feedback.record_owner_question(
        "Allow a supervised canary for compiled policy?",
        "keep_shadow_unexported",
        target="cap-a",
        expires_days=7,
    )
    feedback.record_owner_question_check(
        q_cap_a["question_id"], "codex", "settled", "PR #700 merged", evaluate=False
    )
    settled = feedback.record_owner_question_check(
        q_cap_a["question_id"], "gemini", "settled", "commit 1769d98a landed", evaluate=True
    )
    assert settled["settled"] is True

    q_cap_b = feedback.record_owner_question(
        "  allow  a supervised canary for compiled policy? ",
        "keep_shadow_unexported",
        target="cap-b",
        expires_days=7,
    )
    assert q_cap_b["deduped"] is False
    assert q_cap_b["status"] == "open"
    feedback.owner_questions_for_session()
    with feedback._conn() as c:
        cap_b_status = c.execute(
            "SELECT status FROM owner_questions WHERE question_id=?", (q_cap_b["question_id"],)
        ).fetchone()[0]
    assert cap_b_status == "open"

    ledger_path = tmp_path / "capabilities.json"
    cap = capabilities._blank_capability("cap-b")
    cap["status"] = "retired"
    capabilities._write_ledger_unlocked(ledger_path, {"cap-b": cap})
    attached = capabilities.attach_owner_question("cap-b", q_cap_b, path=ledger_path, timestamp=NOW)
    assert attached["owner_question"]["question_id"] == q_cap_b["question_id"]
    assert attached["owner_question"]["status"] == "open"
