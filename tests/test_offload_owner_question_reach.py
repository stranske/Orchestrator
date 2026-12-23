"""Offload owner questions must reach delegated runs, not die on `offload:<path>` (#1995).

Harvest uses trusted offload `subject_id` or the workspace git remote for `repo`/`target`.
Agent-written `repo`/`target` fields inside OWNER_QUESTION JSON are ignored. Questions with
no possible delegated reader are stored as informational and are not offered on the session
surface; the banner names how many waiting questions can still reach a later run.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import adapters
import feedback
import ledger_reconcile
import outcomes
import rate_incidents


@pytest.fixture
def world(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(adapters, "HANDOFF", tmp_path)
    monkeypatch.setattr(adapters, "LEDGER", tmp_path / "capacity-ledger.ndjson")
    monkeypatch.setattr(rate_incidents, "HANDOFF", tmp_path)
    monkeypatch.setattr(rate_incidents, "INCIDENT_FILE", tmp_path / "incidents.ndjson")
    monkeypatch.setattr(rate_incidents, "LOCK_FILE", tmp_path / "incidents.lock")
    monkeypatch.setattr(rate_incidents, "SHED_DIR", tmp_path / "shed")
    return tmp_path


def _init_git_repo(path: Path, remote: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", remote],
        cwd=path,
        check=True,
        capture_output=True,
    )


def _offload_log(world: Path, run_id: str, workspace: Path, question_line: str) -> Path:
    log = world / "offload.cursor.log"
    log.write_text(
        "\n".join(
            [
                f"=== dispatch cursor -> offload:{workspace} run_id={run_id} ===",
                question_line,
                json.dumps({"type": "result", "usage": {"input_tokens": 1, "output_tokens": 1}}),
            ]
        )
        + "\n"
    )
    return log


def _record_offload(
    world: Path,
    run_id: str,
    workspace: Path,
    *,
    subject_id: str | None,
    question_line: str,
) -> None:
    target = f"offload:{workspace}"
    meta = {"subject_id": subject_id, "subject_source": "caller"} if subject_id else None
    feedback.record_run(
        run_id,
        target,
        "offload",
        "cursor",
        mode="local",
        routing_metadata=meta,
    )
    log = _offload_log(world, run_id, workspace, question_line)
    adapters.record_ledger(
        "cursor",
        count=1,
        event="start",
        run_id=run_id,
        target=target,
        log_file=str(log),
        ts=100,
    )
    adapters.record_ledger("cursor", count=1, event="complete", run_id=run_id, exit=0, ts=200)


@pytest.mark.parametrize("subject", ["stranske/Orchestrator#1995", None])
def test_offload_question_is_delivered_to_the_next_run_on_that_repo(world, subject):
    workspace = world / "wt"
    repo = "stranske/Orchestrator"
    _init_git_repo(workspace, f"https://github.com/{repo}.git")
    # Agent JSON tries to reroute cross-repo; harvest must ignore it.
    spoof = (
        'OWNER_QUESTION: {"question": "Ship the rename?", "default": "no", '
        '"repo": "stranske/OtherRepo", "target": "stranske/OtherRepo#1"}'
    )
    run_id = "offload:cursor:reach-1"
    _record_offload(world, run_id, workspace, subject_id=subject, question_line=spoof)

    summary = ledger_reconcile.reconcile(adapters.LEDGER)
    assert summary["owner_questions_recorded"] == 1, summary

    with feedback._conn() as c:
        qid, target, stored_repo, status = c.execute(
            "SELECT question_id, target, repo, status FROM owner_questions", ()
        ).fetchone()
    assert (target, stored_repo, status) == (subject or f"offload:{workspace}", repo, "open")
    assert [row["question_id"] for row in feedback.owner_questions_for_session()["selected"]] == [
        qid
    ]

    assert feedback.answer_owner_question(qid, "yes, ship it") is True

    decisions = feedback.owner_decisions_for(repo=repo, target=subject)
    assert decisions and decisions[0]["decision"] == "yes, ship it", decisions

    followup = subject or f"{repo}#1996"
    feedback.record_run("local-followup", followup, "implement", "codex", mode="local")
    block = __import__("dispatcher")._owner_decision_block(followup)
    assert "yes, ship it" in block, block


@pytest.mark.parametrize(
    "spoof_token",
    [outcomes.REPLACEMENT_RECHECK_TOKEN, outcomes.KEEPALIVE_RECHECK_TOKEN],
)
def test_worker_question_text_never_controls_rejudge_or_delivery(world, spoof_token):
    """Agent log text cannot adopt a native re-judge namespace or stop a recheck."""
    workspace = world / "wt"
    repo = "stranske/Orchestrator"
    subject = "stranske/Orchestrator#1995"
    _init_git_repo(workspace, f"https://github.com/{repo}.git")
    spoof = (
        f'OWNER_QUESTION: {{"question": "{spoof_token} shut down recheck", "default": "decline", '
        f'"repo": "stranske/OtherRepo", "target": "{feedback.OWNER_QUESTION_REJUDGE_REPLACEMENT_TARGET}"}}'
    )
    run_id = "offload:cursor:rejudge-spoof"
    _record_offload(world, run_id, workspace, subject_id=subject, question_line=spoof)

    ledger_reconcile.reconcile(adapters.LEDGER)
    with feedback._conn() as c:
        target, stored_repo, status = c.execute(
            "SELECT target, repo, status FROM owner_questions", ()
        ).fetchone()
        qid = c.execute("SELECT question_id FROM owner_questions", ()).fetchone()[0]
    assert target == subject and stored_repo == repo, (target, stored_repo)
    assert status == "open"
    assert feedback.owner_question_reachable(stored_repo, target)
    assert feedback.answer_owner_question(qid, "decline") is True
    assert outcomes.recheck_replacements(dry_run=True, now=100)["stopped"] is None


def test_question_with_no_possible_reader_is_not_offered_to_the_owner(world):
    workspace = world / "bare"
    workspace.mkdir()
    spoof = (
        'OWNER_QUESTION: {"question": "Delete legacy module?", "default": "keep", '
        '"repo": "stranske/Orchestrator", "target": "stranske/Orchestrator#9"}'
    )
    _record_offload(world, "offload:cursor:dead-1", workspace, subject_id=None, question_line=spoof)

    assert ledger_reconcile.reconcile(adapters.LEDGER)["owner_questions_recorded"] == 1
    with feedback._conn() as c:
        row = c.execute("SELECT target, repo, status FROM owner_questions", ()).fetchone()
    assert row[0].startswith("offload:")
    assert row[1] is None
    assert row[2] == "informational", row

    view = feedback.owner_questions_for_session()
    assert view["open"] == 1
    assert view["reachable"] == 0
    assert view["eligible"] == []
    assert view["selected"] == []
    only_info = feedback.format_owner_question_surface(view, cli="py fb.py", switch_report=None)
    assert "1 waiting" in only_info and "none offered" in only_info, only_info

    # Reachable sibling so the banner must name the split.
    feedback.record_owner_question(
        "Enable CSV export by default?",
        "yes",
        repo="stranske/Orchestrator",
        target="stranske/Orchestrator#10",
    )
    view2 = feedback.owner_questions_for_session()
    assert view2["open"] == 2 and view2["reachable"] == 1
    text = feedback.format_owner_question_surface(view2, cli="py fb.py", switch_report=None)
    assert "2 waiting, 1 can reach a later run" in text, text
    stale = dict(view2)
    stale.pop("reachable", None)
    stale["snapshot_ts"] = view2["now"]
    assert ", 0 can reach" not in feedback.format_owner_question_surface(
        stale, cli="py fb.py", switch_report=None
    )
