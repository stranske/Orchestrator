"""Defect-named FAIL truth (owner decision 2026-12-11) and the role's two decision rules.

A FAIL is graded only when the blocker named it: the stated repair PR restates one of its
substantive concern bullets (rule R), or a check whose `tests/...py` file the blocker named failed
in the runtime-AC post-merge recheck (rule B). Re-scoring trial 5's decisions with this code gave
graded FAIL 11 (agree 5), PASS 38 (agree 28), uncertified 10.
"""

import json
import sqlite3

import adjudicator_live as live
import roles

BLOCKER = """## Provider Comparison Report

#### openai
- **Verdict:** CONCERNS
- **Concerns:**
  - The recovered-suite identity check does not require a suite `head_sha`: an omitted suite head is treated as matching the merged commit.
  - Acceptance evidence was truncated, so the transcript cannot be verified.
- **Summary:** fine otherwise.

#### anthropic
- **Verdict:** PASS
- **Concerns:**
  - quarantine_marker ignored entirely for passing providers
"""

REPAIR = (
    "Require suite head_sha before trusting recovered suites. The recovered-suite identity check "
    "treated an omitted suite head_sha as matching; now an omitted head is refused."
)


def _filler(n: int) -> list[str]:
    # Distinct unrelated repair texts so the IDF corpus reaches MIN_IDF_CORPUS.
    return [f"Unrelated repair number{i} adjusts widget{i} rendering gadget{i}" for i in range(n)]


def _db(tmp_path, notes: dict) -> sqlite3.Connection:
    path = tmp_path / "brain.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE outcomes(run_id TEXT, notes TEXT)")
        conn.executemany("INSERT INTO outcomes VALUES (?,?)", notes.items())
    return path


def _row(run_id: str, *, decision="reject_blocker", durability="FAIL", body=BLOCKER, **extra):
    return {
        "run_id": run_id,
        "target": f"owner/repo#{run_id}",
        "decision": decision,
        "certification": {"status": "certified"},
        "durability_truth": durability,
        "raw_packet": {"disputed_finding": {"body": body}},
        **extra,
    }


def test_concern_bullets_come_only_from_non_pass_providers():
    bullets = live.concern_bullets(BLOCKER)
    assert len(bullets) == 2 and "head_sha" in bullets[0]
    assert not any("quarantine_marker" in b for b in bullets)


def test_a_repair_that_restates_a_named_defect_makes_the_fail_named(tmp_path):
    texts = {"1": REPAIR, **{str(i + 10): t for i, t in enumerate(_filler(25))}}
    notes = {k: f"later fix PR #{k} states it repairs this change" for k in texts}
    db = _db(tmp_path, notes)
    rows = [_row("1")] + [_row(k, body="") for k in texts if k != "1"]
    live.resolve_fail_named(rows, db, repair_text=lambda repo, n: texts[str(n)])
    named = rows[0]["fail_named"]
    assert named["named"] is True and named["score"] >= live.RESTATEMENT_THRESHOLD, named
    assert "head_sha" in named["words"]
    assert rows[1]["fail_named"]["named"] is False


def test_a_truncation_only_bullet_never_names_a_fail():
    idf = lambda _w: 5.0  # noqa: E731 - every shared word weighs a lot
    only_limit = ["Acceptance evidence was truncated, so the transcript cannot be verified."]
    assert live.restatement_score(only_limit, "evidence truncated transcript", idf)["score"] == 0


def test_a_small_corpus_is_unknown_never_silently_not_named(tmp_path):
    # Latched-gate check, question 4: with a handful of repair texts the IDF weighs every word near
    # zero, so "not named" would be the only reachable answer and the FAIL class would go ungraded.
    db = _db(tmp_path, {"1": "later fix PR #1 states it repairs this change"})
    rows = [_row("1")]
    live.resolve_fail_named(rows, db, repair_text=lambda repo, n: REPAIR)
    assert "unknown" in rows[0]["fail_named"] and "named" not in rows[0]["fail_named"]
    assert live.live_summary(rows)["fail_named_unknown"] == 1


def test_no_stated_repair_is_not_named_and_an_unreadable_repair_is_unknown(tmp_path):
    db = _db(tmp_path, {"1": "", "2": "later fix PR #9 states it repairs this change"})
    rows = [_row("1"), _row("2")]
    live.resolve_fail_named(rows, db, repair_text=lambda repo, n: None)
    assert rows[0]["fail_named"]["named"] is False
    assert "unknown" in rows[1]["fail_named"]


def _transcript(tmp_path, command: str) -> str:
    path = tmp_path / f"recheck-{abs(hash(command))}.json"
    path.write_text(json.dumps({"check_results": [{"status": "FAIL", "command": command}]}))
    return str(path)


def test_a_failing_check_the_blocker_named_makes_an_acceptance_fail_named(tmp_path):
    body = "## LLM Evaluation Report\n\n### Concerns\n- tests/test_suite_head.py fails on main\n"
    named = _row(
        "1",
        body=body,
        acceptance_truth={
            "truth": "FAIL",
            "transcript_path": _transcript(tmp_path, "pytest -q tests/test_suite_head.py"),
        },
    )
    unnamed = _row(
        "2",
        acceptance_truth={
            "truth": "FAIL",
            "transcript_path": _transcript(tmp_path, "pytest -q tests/test_other.py"),
        },
    )
    unreadable = _row("3", acceptance_truth={"truth": "FAIL", "transcript_path": "/nonexistent"})
    live.resolve_fail_named([named, unnamed, unreadable], _db(tmp_path, {}))
    assert named["fail_named"] == {
        "named": True,
        "rule": "failing_check",
        "files": ["tests/test_suite_head.py"],
    }
    assert unnamed["fail_named"]["named"] is False
    assert "unknown" in unreadable["fail_named"]


def test_named_mode_grades_only_named_fails(monkeypatch):
    rows = [
        _row("1", fail_named={"named": True}),
        _row("2", fail_named={"named": False}),
        _row("3", durability="PASS"),
    ]
    for row in rows:
        row["later_truth"] = row["durability_truth"]
    monkeypatch.setattr(live.retro, "_refresh_saved_verdicts", lambda rows, db: None)
    monkeypatch.setattr(live, "acceptance_truths", lambda shas, db=None: {})
    monkeypatch.setattr(live, "scaffold_only_merge", lambda row: True)  # never counted in `named`
    live.refresh_truth(rows, env={})
    assert [r["later_truth"] for r in rows] == ["FAIL", None, None]
    assert live.truth_mode({}) == live.NAMED_TRUTH_MODE
    assert live.truth_mode({live.TRUTH_SWITCH: "visible"}) == live.VISIBLE_TRUTH_MODE


def test_the_role_prompt_carries_both_defect_rules():
    prompt = roles._adjudicator_prompt({"case": {}, "context": ""})
    for line in roles.ADJUDICATOR_DEFECT_RULES:
        assert prompt.count(line) == 1, line
    assert "never reject it as outside the disputed criteria" in prompt
    assert "A check that FAILED on the evaluated commit supports the blocker" in prompt
