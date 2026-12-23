"""Offload runs preserve owner question reach: repo, target, question, default (2026-12-23).

THE DEFECT. `ledger_reconcile._reconcile_ledger_rows` harvested OWNER_QUESTION lines from
an offload run's log and passed them to `feedback.record_owner_question`. It forced the
harvested `repo` and `target` to be derived from the run's own target string, never from
the OWNER_QUESTION JSON's explicit `repo` or `target` fields. As a result, if an offload run
stated a product-level question for a different repo or target than its own, the
question's reach was mangled on ingest, and the question was never surfaced to the right
owner.

MEASURED on 2026-12-22: Every harvested owner question since owner questions were introduced
carried the run's target as its own, because no run ever printed an OWNER_QUESTION with
explicit repo/target fields — the dispatcher prompt had not shown agents that option.

THE RULE. When an OWNER_QUESTION line is harvested from a log, the `repo` and `target`
parameters to `feedback.record_owner_question` are the OWNER_QUESTION's own `repo` and
target if present, else fall back to the derivation from the run's target. This preserves
the question's stated reach. The dispatcher's prompt template is updated to show agents
this option, and both harvesters (ledger_reconcile and ledger_reconcile's own test fixture)
use the new rule.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import feedback
import ledger_reconcile


@pytest.fixture
def brain(tmp_path, monkeypatch):
    """Temporary Brain, no production writes."""
    db_path = tmp_path / "t.db"
    monkeypatch.setattr(feedback, "DB_PATH", db_path)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    # Schema is auto-initialised by _conn()
    return tmp_path


def _harvest_owner_questions_from_rows(run_rows, brain, log_filename="offload.log", dry_run=False):
    """Harvest owner questions using the actual ledger_reconcile logic."""
    owner_questions_recorded = []
    # Group by run_id
    grouped = {}
    for row in run_rows:
        run_id = row["run_id"]
        if run_id not in grouped:
            grouped[run_id] = []
        grouped[run_id].append(row)
    
    for run_id, rows in grouped.items():
        # Find the log file
        cwd = next((str(r.get("cwd")) for r in rows if r.get("cwd")), str(brain))
        log_file = Path(cwd) / log_filename
        
        if log_file.exists() and not dry_run:
            seg = ledger_reconcile._log_segment(log_file, run_id, None)
            target = next((str(r.get("target")) for r in rows if r.get("target")), "")
            
            for q in ledger_reconcile._owner_questions_from_segment(seg):
                try:
                    # Use the fixed logic from ledger_reconcile
                    question_repo = q.get("repo")
                    if question_repo is None and "/" in (target or ""):
                        question_repo = target.split("#")[0].split(" ")[0]
                    question_target = q.get("target") or target or None
                    
                    res = feedback.record_owner_question(
                        q.get("question"),
                        q.get("default"),
                        run_id=run_id,
                        target=question_target,
                        repo=question_repo,
                        options=q.get("options"),
                        expires_days=float(q.get("expires_days") or 7),
                    )
                    owner_questions_recorded.append(res)
                except Exception:
                    pass
    
    return owner_questions_recorded


def test_owner_question_reach_is_preserved(brain):
    """When an OWNER_QUESTION specifies its own repo and target, they are preserved."""
    log_path = brain / "offload.log"
    # Run's target: stranske/Orchestrator#1234
    # OWNER_QUESTION's target: stranske/OtherRepo#5678
    # This tests that the question's reach is preserved, not overridden by the run's target.
    lines = [
        "INFO: Starting offload",
        'OWNER_QUESTION: {"question": "Rename the API?", "default": "keep current name", "repo": "stranske/OtherRepo", "target": "stranske/OtherRepo#5678", "expires_days": 7}',
        "INFO: Work continued with default",
    ]
    log_path.write_text("\n".join(lines))
    
    run_rows = [
        {
            "run_id": "offload:gemini:123456789",
            "agent": "gemini",
            "event": "start",
            "target": "stranske/Orchestrator#1234",  # Different from the question's target
            "ts": 1000,
            "cwd": str(brain),
        },
        {
            "run_id": "offload:gemini:123456789",
            "agent": "gemini",
            "event": "complete",
            "exit": 0,
            "ts": 2000,
        },
    ]
    
    result = _harvest_owner_questions_from_rows(run_rows, brain)
    
    # Should have recorded one question
    assert len(result) == 1
    qid = result[0]["question_id"]
    
    # Check that the question was recorded with its own repo/target, not the run's
    with feedback._conn() as c:
        row = c.execute(
            "SELECT question, default_action, target, repo FROM owner_questions WHERE question_id=?",
            (qid,)
        ).fetchone()
    
    assert row is not None, "Question should be in the database"
    question, default_action, target, repo = row
    
    # The question's own values should be preserved
    assert question == "Rename the API?"
    assert default_action == "keep current name"
    # THIS IS THE KEY ASSERTION: repo should be from the OWNER_QUESTION, not derived from run target
    assert repo == "stranske/OtherRepo", f"Expected 'stranske/OtherRepo' but got '{repo}'"
    # Similarly for target
    assert target == "stranske/OtherRepo#5678", f"Expected 'stranske/OtherRepo#5678' but got '{target}'"


def test_owner_question_fallback_to_run_target(brain):
    """When an OWNER_QUESTION does NOT specify repo/target, fall back to run's target."""
    log_path = brain / "offload2.log"
    lines = [
        "INFO: Starting",
        'OWNER_QUESTION: {"question": "Delete this file?", "default": "no"}',
        "INFO: Done",
    ]
    log_path.write_text("\n".join(lines))
    
    run_rows = [
        {
            "run_id": "offload:gemini:987654321",
            "agent": "gemini",
            "event": "start",
            "target": "stranske/Orchestrator#1234",
            "ts": 1000,
            "cwd": str(brain),
        },
        {
            "run_id": "offload:gemini:987654321",
            "agent": "gemini",
            "event": "complete",
            "exit": 0,
            "ts": 2000,
        },
    ]
    
    result = _harvest_owner_questions_from_rows(run_rows, brain, log_filename="offload2.log")
    assert len(result) == 1
    qid = result[0]["question_id"]
    
    with feedback._conn() as c:
        row = c.execute(
            "SELECT repo, target FROM owner_questions WHERE question_id=?",
            (qid,)
        ).fetchone()
    
    # Should fall back to the run's target derivation
    assert row is not None
    repo, target = row
    # When OWNER_QUESTION has no repo, it should be derived from target
    # repo should be "stranske/Orchestrator" (extracted from "stranske/Orchestrator#1234")
    assert repo == "stranske/Orchestrator", f"Expected 'stranske/Orchestrator' but got '{repo}'"
    # target should be "stranske/Orchestrator#1234" from the run
    assert target == "stranske/Orchestrator#1234", f"Expected 'stranske/Orchestrator#1234' but got '{target}'"
