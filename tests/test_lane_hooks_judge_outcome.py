"""closer:judge's outcome reader, from truth the judge did not write (2026-12-10).

The closer's disposition IS the judge's ruling at closer:judge (close -> met, followup -> followup), so
scoring the hook with it reads a review that makes the judge catch more gaps as a loss. These fixtures
pin the replacement: a close is scored by the merged PR's swept durability, a follow-up by whether the
follow-up issue it filed was later closed by a merged PR."""

import json
import sqlite3

import lane_hooks as lh

SINCE = 1_800_000_000
T = SINCE + 60
REPO = "o/r"


def _outcomes(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def _rounds(path, items, ts="2027-01-15T08:01:00Z"):
    path.write_text(json.dumps({"ts": ts, "items": items}) + "\n")
    return path


def _brain(path, rows):
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE runs (run_id TEXT, target TEXT, pr_number INTEGER);
        CREATE TABLE outcomes (run_id TEXT, merged INTEGER, durability TEXT, failure_class TEXT);
        """)
    for i, (target, pr, merged, durability, failure) in enumerate(rows):
        con.execute("INSERT INTO runs VALUES (?,?,?)", (f"r{i}", target, pr))
        con.execute("INSERT INTO outcomes VALUES (?,?,?,?)", (f"r{i}", merged, durability, failure))
    con.commit()
    con.close()
    return path


def _row(issue, disposition, pr, ts=T, rule=""):
    return {
        "issue": f"{REPO}#{issue}",
        "disposition": disposition,
        "pr": pr,
        "ts": ts,
        "rule": rule,
    }


def _reader(tmp_path):
    outcomes = _outcomes(
        tmp_path / "outcomes.jsonl",
        [
            _row(1, "met", 101),  # merged PR swept durable
            _row(2, "met", 102),  # merged PR broke later
            _row(3, "met", 103),  # merged PR still pending
            _row(4, "met", 104),  # its only label is in an excluded failure class
            _row(5, "followup", 105),  # follow-up #50 later met by a merged PR
            _row(6, "followup", 106),  # follow-up #60 closed obsolete
            _row(7, "followup", 107),  # follow-up #70 still open
            _row(8, "followup", 108),  # backlog follow-up #80 later met
            _row(9, "parked", 109),
            _row(10, "met", 110, ts=SINCE - 10),  # before the assignment: not this ruling
            _row(11, "followup", 111, rule="unmet criteria moved to #90"),  # number only in rule
            _row(50, "met", 150, ts=T + 9000),
            _row(60, "obsolete", 0, ts=T + 9000),
            _row(80, "met", 180, ts=T + 9000),
            _row(90, "followup", 190, ts=T + 9000),
        ],
    )
    rounds = _rounds(
        tmp_path / "rounds.jsonl",
        [
            {"target": f"{REPO}#5", "action": "followup", "followup": 50},
            {"target": f"{REPO}#6", "action": "followup", "followup": 60},
            {"target": f"{REPO}#7", "action": "followup", "followup": 70},
            {"target": f"{REPO}#8", "action": "followup", "followup": 80, "route": "backlog"},
        ],
    )
    db = _brain(
        tmp_path / "brain.db",
        [
            (f"{REPO}#101", 101, 1, "durable", None),
            (f"{REPO}#102", 102, 1, "broke_later", None),
            (f"{REPO}#7", 102, 1, "durable", None),  # same PR found by pr_number: broke wins
            (f"{REPO}#103", 103, 1, "pending", None),
            (f"{REPO}#104", 104, 1, "broke_later", "unjudgeable_merge"),
            ("x/y#101", 101, 1, "broke_later", None),  # another repo's PR 101: not ours
        ],
    )
    return lh.judge_outcome(outcomes, rounds_path=rounds, db=db)


def test_close_is_scored_by_the_merged_prs_swept_durability(tmp_path):
    read = _reader(tmp_path)
    assert read(f"{REPO}#1", SINCE) is True
    assert read(f"{REPO}#2", SINCE) is False
    assert read(f"{REPO}#3", SINCE) is None  # pending: the sweep has not judged it
    assert read(f"{REPO}#4", SINCE) is None  # excluded failure class is never a verdict


def test_followup_is_scored_by_what_became_of_the_followup_issue(tmp_path):
    read = _reader(tmp_path)
    assert read(f"{REPO}#5", SINCE) is True  # the gaps were real: a merged PR closed them
    assert read(f"{REPO}#6", SINCE) is False  # nothing was needed
    assert read(f"{REPO}#7", SINCE) is None  # still open
    assert read(f"{REPO}#8", SINCE) is True  # the backlog route does not decide it
    assert read(f"{REPO}#11", SINCE) is True  # number read from the rule when the journal lacks it


def test_no_truth_is_unknown_never_a_failure(tmp_path):
    read = _reader(tmp_path)
    assert read(f"{REPO}#9", SINCE) is None  # parked
    assert read(f"{REPO}#10", SINCE) is None  # ruled before this assignment
    assert read(f"{REPO}#999", SINCE) is None  # nothing recorded


def test_closer_judge_is_scored_by_judge_outcome_not_the_disposition():
    """The hook must not fall back to closer_outcome, whose `met` is the judge's own ruling."""
    assert lh.HOOK_OUTCOME_READERS[lh.CLOSER_JUDGE_HOOK] is lh.judge_outcome


def test_a_followup_the_review_caused_is_not_scored_as_a_loss(tmp_path):
    """The defect this reader exists for: closer_outcome reads the same follow-up as a failure."""
    read = _reader(tmp_path)
    assert lh.closer_outcome(tmp_path / "outcomes.jsonl")(f"{REPO}#5", SINCE) is False
    assert read(f"{REPO}#5", SINCE) is True


def test_absent_outcomes_journal_reads_as_unknown_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(lh, "_state_dir", lambda: tmp_path)
    read = lh.judge_outcome()
    assert read(f"{REPO}#1", SINCE) is None


def test_missing_journal_or_brain_is_unknown_not_an_error(tmp_path):
    """The monitor reads this reader at every report; absent inputs must read as unmeasured."""
    outcomes = _outcomes(
        tmp_path / "outcomes.jsonl",
        [
            _row(1, "met", 101),
            _row(11, "followup", 111, rule="unmet criteria moved to #90"),
            _row(90, "met", 190, ts=T + 9000),
        ],
    )
    read = lh.judge_outcome(
        outcomes, rounds_path=tmp_path / "absent.jsonl", db=tmp_path / "absent.db"
    )
    assert read(f"{REPO}#1", SINCE) is None
    assert read(f"{REPO}#11", SINCE) is True  # the rule still names the follow-up
