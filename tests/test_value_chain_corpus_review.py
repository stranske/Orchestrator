"""partitioned-review's value-chain row in its corpus situation (2026-12-12).

The owner moved partitioned-review off `closer:judge` to corpus reviews (PR #1753). Its row was still
measured from the judge journal, where it would read zero demand and be taken for "no demand" (A1).
These tests pin the new population: corpora of >= 20 items that a LEAD disposed (research-program D4
verifications, repo-audit phase-3 candidate sets), counted whether or not the review ran; the rest of
the chain from the PRC-1 trial record; an unread source unmeasured, never zero; and a measured empty
population printed as `no_situation`, never as "no demand".
"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pytest

import capabilities
import feedback
import lane_hooks
import partitioned_review as pr
import value_chain_monitor as monitor

NOW = 1_800_000_000
IN = NOW - 3600
OLD = NOW - (monitor.WINDOW_DAYS + 5) * 86400
CAP = "partitioned-review"

# The row's closer:judge history reads the live ledger and closer journals; these tests pin the corpus
# population, so it is stubbed here and tested on its own fixture below (the real reader kept here).
_REAL_JUDGE_HISTORY = monitor._judge_hook_history
_STUB_HISTORY = {"hook": "closer:judge", "unmeasured": "stubbed in the corpus tests"}


@pytest.fixture(autouse=True)
def _no_live_judge_history(monkeypatch):
    monkeypatch.setattr(monitor, "_judge_hook_history", lambda *a, **kw: dict(_STUB_HISTORY))


# The D4 surface was unbound on 2026-12-19 (owner decision after PRC-4). These tests pin how the row
# reads a BOUND D4 surface, so they bind it here; the unbound reading has its own test below, and the
# declared table's state is pinned in test_partitioned_review_trial.
@pytest.fixture(autouse=True)
def _d4_surface_bound(monkeypatch):
    import capability_advisor as ca

    monkeypatch.setitem(
        ca.SURFACE_BINDINGS, pr.RESEARCH_REVIEW_SURFACE, {CAP: "bound for the test"}
    )


def _iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _d4_table(n):
    return "\n".join(
        f"| https://github.com/stranske/Ready/pull/{i} | https://github.com/stranske/Ready/issues/{i} "
        f"| {'PARTIAL' if i % 5 == 0 else 'VERIFIED'} |"
        for i in range(1, n + 1)
    )


def _program(tmp_path, units):
    """A research-program home whose queue holds `units`: (id, status, done_ts, artifact text|None)."""
    home = tmp_path / "rp"
    (home / "artifacts").mkdir(parents=True)
    rows = []
    for uid, status, done, text in units:
        out = home / "artifacts" / f"{uid}.md"
        if text is not None:
            out.write_text(text)
        row = {"id": uid, "status": status, "out": str(out)}
        if done is not None:
            row["done_at"] = _iso(done)
        rows.append(json.dumps(row))
    (home / "queue.jsonl").write_text("\n".join(rows) + "\nnot json\n")
    return home


def _trial(tmp_path, rows):
    path = tmp_path / "corpus-trials.jsonl"
    path.write_text(
        "".join(json.dumps({"trial": pr.SECOND_READER_TRIAL, **r}) + "\n" for r in rows)
    )
    return path


def _truths(directory, truths):
    """PRC-4's truth record beside the trial record: the latest answer per review-only finding."""
    path = directory / pr.second_reader_truth_path().name
    path.write_text(
        "".join(
            json.dumps(
                {
                    "trial": pr.SECOND_READER_TRIAL,
                    "rule": pr.SECOND_READER_RULE,
                    "unit": pr._canonical_d4_key(key),
                    "truth": truth,
                }
            )
            + "\n"
            for key, truth in truths.items()
        )
    )
    return path


def _counted(ref, corpus_id, *, uplift=(), lead_only=(), ts=IN, items=24):
    return {
        "surface": pr.RESEARCH_REVIEW_SURFACE,
        "corpus_ref": ref,
        "corpus_id": corpus_id,
        "status": "scored",
        "items": items,
        "ts": ts,
        "partitions_total": 4,
        "partitions_complete": 4,
        "uplift": list(uplift),
        "lead_only": list(lead_only),
        "item_order": sorted({*uplift, *lead_only}),
    }


def test_demand_counts_lead_disposed_corpora_of_twenty_or_more_independently_of_the_review(
    tmp_path,
):
    home = _program(
        tmp_path,
        [
            ("D4-verify-merged-a", "done", IN, _d4_table(24)),  # qualifies
            ("D4-verify-merged-b", "done", IN, _d4_table(11)),  # measured, too small
            ("D4-verify-merged-c", "done", OLD, _d4_table(30)),  # before the window
            ("D4-verify-merged-d", "claimed", None, _d4_table(30)),  # not disposed yet
            ("D-audit-Ready--x", "done", IN, "Scorecard: …\nPhase 3 candidates: 26\n"),  # qualifies
            ("D-audit-Ready--y", "done", IN, "Scorecard: …\n**Phase 3 candidates:** 3\n"),
            ("D-audit-Ready--z", "done", IN, "Scorecard: … (no count stated)\n"),  # unsized
            ("D4-verify-merged-e", "done", IN, None),  # artifact unread
            ("A-verify-Ready", "done", IN, _d4_table(40)),  # another unit type
        ],
    )
    members, unknown = monitor._corpus_review_demand(NOW, home)
    assert sorted(p.rsplit("/", 1)[-1] for p in members) == [
        "D-audit-Ready--x.md",
        "D4-verify-merged-a.md",
    ]
    assert unknown == {"unsized": 1, "unread": 1}

    row = monitor._corpus_review_population(NOW, home, tmp_path / "no-trial-yet.jsonl")
    assert row["demand"] == 2 and row["demand_unknown"] == 2
    assert row["demand_unknown_label"] == (
        "1 audit rounds state no phase-3 candidate count / 1 unread artifacts"
    )
    # No trial record yet is a measured zero for the chain, not an unread one.
    assert row["usable"] == 0 and row["situation_chain"]["invocation_count"] == 0


@pytest.mark.parametrize(
    "line",
    [
        "Phase 3 candidates: 23",
        "**Phase 3 candidates:** 23",
        "**Phase 3 candidates**: 23",
        "`Phase 3 candidates: 23`",  # the brief's own spelling, copied verbatim
        "- Phase 3 candidates: 23",
        "* **Phase 3 candidates:** 23",
        "> Phase 3 candidates: 23",
        "| Phase 3 candidates: 23 |",
    ],
)
def test_an_audit_round_states_its_count_under_any_markdown_wrapper(tmp_path, line):
    """BREAK DEMO: the pre-2026-12-14 pattern (`^\\s*\\**Phase 3 …`) read the backtick, bullet,
    quote and table forms as no count stated, so a round that followed the brief verbatim counted as
    unknown demand."""
    home = _program(tmp_path, [("D-audit-Ready--x", "done", IN, f"Scorecard: …\n{line}\n")])
    members, unknown = monitor._corpus_review_demand(NOW, home)
    assert len(members) == 1 and unknown == {"unsized": 0, "unread": 0}


def test_a_count_inside_a_sentence_is_not_the_stated_line(tmp_path):
    home = _program(
        tmp_path,
        [("D-audit-Ready--x", "done", IN, "Scorecard: …; Phase 3 candidates: 23 last round\n")],
    )
    assert monitor._corpus_review_demand(NOW, home) == (set(), {"unsized": 1, "unread": 0})


def test_a_row_without_a_done_stamp_is_placed_by_its_artifact_time(tmp_path):
    home = _program(tmp_path, [("D4-verify-merged-a", "done", None, _d4_table(22))])
    art = home / "artifacts" / "D4-verify-merged-a.md"
    import os

    os.utime(art, (IN, IN))
    assert len(monitor._corpus_review_demand(NOW, home)[0]) == 1
    os.utime(art, (OLD, OLD))
    assert monitor._corpus_review_demand(NOW, home) == (set(), {"unsized": 0, "unread": 0})


def test_the_chain_reads_the_trial_record_in_corpus_units(tmp_path):
    home = _program(tmp_path, [])
    a, b, c = (str(tmp_path / n) for n in ("a.md", "b.md", "c.md"))
    trial = _trial(
        tmp_path,
        [
            # complete, disagrees with the lead, review found a lead-missed defect: success
            _counted(a, "ca", uplift=["stranske/Ready#1"], lead_only=["stranske/Ready#2"]),
            # complete and agrees with the lead everywhere: usable, never acted on
            _counted(b, "cb"),
            # ran, a partition incomplete: invoked, not usable
            {**_counted(c, "cc", uplift=["stranske/Ready#9"]), "status": "incomplete"},
            # consulted for a qualifying corpus, not offered: a situation, not offered
            {
                "surface": pr.RESEARCH_REVIEW_SURFACE,
                "corpus_ref": str(tmp_path / "d.md"),
                "status": "not_offered",
                "items": 30,
                "ts": IN,
            },
            # offered, no witness seats: offered, never invoked
            {
                "surface": pr.RESEARCH_REVIEW_SURFACE,
                "corpus_ref": str(tmp_path / "e.md"),
                "status": "no_witnesses",
                "items": 21,
                "ts": IN,
            },
            {
                "surface": pr.RESEARCH_REVIEW_SURFACE,
                "corpus_ref": "f",
                "status": "too_small",
                "items": 11,
                "ts": IN,
            },
            _counted(str(tmp_path / "old.md"), "cold", uplift=["stranske/Ready#7"], ts=OLD),
            # an interactive phase-3 corpus the queue never sees
            {**_counted("audit", "caudit"), "surface": "repo-audit:phase-3", "repository": "o/r"},
        ],
    )
    row = monitor._corpus_review_population(NOW, home, trial)
    chain = row["situation_chain"]
    assert row["demand"] == 6  # a, b, c, d, e and the interactive audit; too small and old are out
    assert chain["offered"] == 5 and chain["invocation_count"] == 4
    assert row["usable"] == 3
    # The row's success label names the CURRENT trial's truth source (it said PRC-4 after PRC-5 began):
    # tied to pr.TRIAL_ID, so the next re-registration fails here until the label follows it.
    assert chain["success_scope"] == monitor.CORPUS_SUCCESS_SCOPE
    assert (
        f"truth no reader wrote: {pr.TRIAL_ID} (repo-audit phase-3 lists)" in chain["success_scope"]
    )
    # PRC-4: acted on is a review-only finding in the second reader's population; outcome needs its
    # truth final, success needs it REAL. Before any truth: acted on only.
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (1, 0, 0)
    _truths(tmp_path, {"stranske/Ready#1": pr.TRUTH_NOT_REAL})
    chain = monitor._corpus_review_population(NOW, home, trial)["situation_chain"]
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (1, 1, 0)
    _truths(tmp_path, {"stranske/Ready#1": pr.TRUTH_REAL})
    chain = monitor._corpus_review_population(NOW, home, trial)["situation_chain"]
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (1, 1, 1)
    assert monitor.corpus_review_acted(NOW, trial_file=trial) == 1
    assert monitor.corpus_review_acted(NOW, since=IN + 1, trial_file=trial) == 0


def _row(tmp_path, monkeypatch, population):
    ledger = tmp_path / "capabilities.json"
    capabilities.register(CAP, {"status": "wired"}, ledger)
    section = monitor.report(
        now=NOW, path=ledger, env={}, inputs={"edges": [], "populations": {CAP: population}}
    )
    return section["rows"][0], "\n".join(monitor.format_lines(section))


def test_a_zero_population_prints_no_situation_never_no_demand(tmp_path, monkeypatch):
    """BREAK DEMO (2026-12-12): a measured empty population is `no_situation`; an unread queue, a zero
    beside unsized rounds, or an unread trial record is unmeasured. Deliberate breaks, each reverted
    by string and recorded in the PR: (1) `_corpus_review_demand` returning an empty population when
    the queue is unreadable -> this test fails on `demand unmeasured`; (2) the zero-with-unknowns rule
    removed -> this test fails on the unsized case reading `no_situation`."""
    empty = _program(tmp_path / "empty", [("D4-verify-merged-a", "done", IN, _d4_table(5))])
    trial = tmp_path / "no-trial.jsonl"
    row, text = _row(tmp_path, monkeypatch, monitor._corpus_review_population(NOW, empty, trial))
    assert row["situation_count"] == 0 and row["first_break"] == "no_situation"
    assert "first_break no_situation" in text and "no demand" not in text
    assert "demand 0 (corpora of >= 20 items" in text

    # The program's queue unreadable: unmeasured, never zero.
    missing = tmp_path / "no-program"
    row, text = _row(
        tmp_path / "u", monkeypatch, monitor._corpus_review_population(NOW, missing, trial)
    )
    assert row["situation_count"] is None and row["first_break"] is None
    assert f"{CAP}: demand unmeasured" in text and "no_situation" not in text

    # Only unsized audit rounds: a zero beside unknowns is unmeasured, not "no situation".
    unsized = _program(tmp_path / "unsized", [("D-audit-R--x", "done", IN, "Scorecard: …\n")])
    row, text = _row(
        tmp_path / "s", monkeypatch, monitor._corpus_review_population(NOW, unsized, trial)
    )
    assert row["situation_count"] is None and row["first_break"] is None
    assert "no_situation" not in text

    # Demand measured, the trial record unreadable: the chain is unmeasured from invocation on.
    unreadable = tmp_path / "trial-dir.jsonl"
    unreadable.mkdir()
    full = _program(tmp_path / "full", [("D4-verify-merged-a", "done", IN, _d4_table(25))])
    row, text = _row(
        tmp_path / "t", monkeypatch, monitor._corpus_review_population(NOW, full, unreadable)
    )
    assert row["situation_count"] == 1 and row["invocation_count"] is None
    assert row["first_break"] is None and "no_situation" not in text

    # Queue demand is zero and the trial record is unreadable: unmeasured, never `no_situation`
    # (interactive phase-3 corpora exist only in corpus-trials.jsonl).
    row, text = _row(
        tmp_path / "z", monkeypatch, monitor._corpus_review_population(NOW, empty, unreadable)
    )
    assert row["situation_count"] is None and row["invocation_count"] is None
    assert row["first_break"] is None and "no_situation" not in text


def test_queued_audit_scored_under_phase3_surface_is_not_double_counted(tmp_path, monkeypatch):
    """A queued D-audit-* artifact scored under `repo-audit:phase-3` with its artifact path as
    `corpus_ref` shares the queue's realpath key rather than counting as two situations, while
    directory paths and bare slugs stay distinct by corpus identity."""
    home = _program(
        tmp_path,
        [("D-audit-Ready--x", "done", IN, "Scorecard: …\nPhase 3 candidates: 26\n")],
    )
    artifact = str(home / "artifacts" / "D-audit-Ready--x.md")
    trial = _trial(
        tmp_path,
        [
            {
                **_counted(artifact, "caudit-queued", uplift=["stranske/Ready#1"]),
                "surface": "repo-audit:phase-3",
                "repository": "stranske/Ready",
            }
        ],
    )
    pop = monitor._corpus_review_population(NOW, home, trial)
    assert pop["demand"] == 1
    assert pop["usable"] == 1
    # An audit assertion is no merged PR, so no truth source reads it: usable, never acted on (PRC-4).
    assert pop["situation_chain"]["outcome_success"] == 0

    # Distinct phase-3 audits pointing at the same repo directory do not collapse onto one key.
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    dirs_root = tmp_path / "dirs"
    dirs_root.mkdir()
    dir_trial = _trial(
        dirs_root,
        [
            {
                **_counted(str(repo_dir), "caudit-dir-1"),
                "surface": "repo-audit:phase-3",
                "repository": "stranske/Ready",
            },
            {
                **_counted(str(repo_dir), "caudit-dir-2"),
                "surface": "repo-audit:phase-3",
                "repository": "stranske/Ready",
            },
        ],
    )
    dir_pop = monitor._corpus_review_population(
        NOW, _program(tmp_path / "empty-dir", []), dir_trial
    )
    assert dir_pop["demand"] == 2

    # A bare slug `corpus_ref` must not collide with a file of the same name in CWD.
    (tmp_path / "audit").write_text("unrelated cwd file\n")
    monkeypatch.chdir(tmp_path)
    slug_row = {
        **_counted("audit", "caudit-slug"),
        "surface": "repo-audit:phase-3",
        "repository": "stranske/Ready",
    }
    assert monitor._corpus_key(slug_row) == "corpus:caudit-slug"


def test_qualifying_demand_with_no_review_breaks_at_not_offered(tmp_path, monkeypatch):
    """The live reading on 2026-12-12: corpora arrived and nothing offered the review for any of them.
    The break is named at the first missing step, never at demand."""
    full = _program(tmp_path, [("D4-verify-merged-a", "done", IN, _d4_table(25))])
    population = monitor._corpus_review_population(NOW, full, tmp_path / "none.jsonl")
    row, text = _row(tmp_path, monkeypatch, population)
    assert row["situation_count"] == 1 and row["first_break"] == "not_offered"
    assert "invocation 0 (qualifying corpora the witness review ran on" in text


def test_fabricated_citation_suppresses_corpus_outcome_success(tmp_path, monkeypatch):
    """PRC-1 FAILs the trial when any counted corpus carries a fabricated path citation, even when
    the same corpus also confirms a valid uplift (b) item. `_corpus_trial_chain` must withhold
    `outcome_success` so `capabilities.auto_renew_on_outcomes` never receives a false renewal signal
    (gemini adversarial review on merged #1774).

    BREAK DEMO: clear the `fabricated` guard on the success branch in `_corpus_trial_chain` and this
    test fails with `outcome_success == 1`, `first_break == 'works'`, and auto-renewal triggered
    while `discordance_status` verdict stays FAIL."""
    monkeypatch.setattr(
        pr, "trial_terminal_path", lambda *a: tmp_path / "corpus-trial-terminal.json"
    )

    def _finding(key, ref):
        return {
            "item_id": key,
            "assertion_key": key,
            "disposition": "remaining",
            "summary": "defect",
            "evidence": [{"type": "current_code", "ref": ref, "observation": "obs"}],
            "confidence": "high",
            "recommended_action": None,
        }

    # Score a real synthesis with one valid uplift item and one fabricated citation.
    synthesis = {
        "partition_statuses": [
            {"partition_id": "p0", "status": "complete"},
            {"partition_id": "p1", "status": "complete"},
        ],
        "categories": {
            **{k: [] for k in pr.CATEGORY_KEYS},
            "confirmed_defects": [
                _finding("stranske/Ready#1", "src/app.py:3"),
                _finding("stranske/Ready#1", "src/app.py:3"),
                _finding("stranske/Ready#2", "src/app.py:99"),
                _finding("stranske/Ready#2", "src/app.py:99"),
            ],
        },
        "adjudication": {"conflicts": [], "unresolved_design_dispositions": []},
        "adjudicator": None,
    }
    scored = pr.score_trial(
        synthesis,
        lead_defects=set(),
        tip_lines=lambda _group, path: 10 if path == "src/app.py" else None,
    )
    assert scored["uplift"] == ["stranske/Ready#1"]
    assert scored["fabricated"] == [
        {"assertion_key": "stranske/Ready#2", "ref": "src/app.py:99"},
        {"assertion_key": "stranske/Ready#2", "ref": "src/app.py:99"},
    ]
    status = pr._score_row_status(synthesis, scored)
    assert status == "scored"

    ref = str(tmp_path / "a.md")
    trial = _trial(
        tmp_path,
        [
            {
                **_counted(
                    ref,
                    "ca",
                    uplift=scored["uplift"],
                    lead_only=scored["lead_only"],
                ),
                "status": status,
                "partitions_total": scored["partitions_total"],
                "partitions_complete": scored["partitions_complete"],
                "fabricated": scored["fabricated"],
            }
        ],
    )
    assert (
        pr.discordance_status(pr.trial_rows(trial, trial=pr.SECOND_READER_TRIAL))["verdict"]
        == "FAIL"
    )
    _truths(tmp_path, {"stranske/Ready#1": pr.TRUTH_REAL})  # so only the guard withholds success
    chain = monitor._corpus_trial_chain(NOW, trial_file=trial)
    assert len(chain["success"]) == 0, chain
    pop = monitor._corpus_review_population(NOW, _program(tmp_path, []), trial)
    situation_chain = pop["situation_chain"]
    assert (
        situation_chain["acted_on"],
        situation_chain["outcome"],
        situation_chain["outcome_success"],
    ) == (1, 1, 0), situation_chain

    # Verify the monitor row and capabilities.auto_renew_on_outcomes both reject false success.
    ledger = tmp_path / "report" / "capabilities.json"
    ledger.parent.mkdir(parents=True)
    capabilities.register(CAP, {"status": "wired", "expiry": NOW + 86400}, ledger)
    section = monitor.report(
        now=NOW, path=ledger, env={}, inputs={"edges": [], "populations": {CAP: pop}}
    )
    row = section["rows"][0]
    assert row["outcome_success"] == 0 and row["first_break"] == "no_success", row
    renew = capabilities.auto_renew_on_outcomes(
        section["rows"], now=NOW, horizon_days=7, path=ledger, env={}
    )
    assert renew["renewed"] == [] and renew["refused"] == [], renew
    assert any(
        entry["capability_id"] == CAP
        and entry["success"] == 0
        and entry["first_break"] == "no_success"
        for entry in renew["no_outcome"]
    ), renew


def test_fabricated_row_dominates_clean_row_for_same_corpus_key(tmp_path):
    """If two counted rows share a corpus key and either carries a fabricated citation,
    `_corpus_trial_chain` must not credit `success` regardless of row order."""
    ref = str(tmp_path / "dup.md")
    clean = _counted(ref, "c-dup", uplift=["stranske/Ready#1"])
    fabricated = {
        **_counted(ref, "c-dup", uplift=["stranske/Ready#1"]),
        "fabricated": [{"assertion_key": "x", "ref": "src/missing.py:1"}],
    }
    for name, ordered in (("clean_first", [clean, fabricated]), ("fab_first", [fabricated, clean])):
        trial_dir = tmp_path / name
        trial_dir.mkdir()
        trial = _trial(trial_dir, ordered)
        _truths(trial_dir, {"stranske/Ready#1": pr.TRUTH_REAL})
        chain = monitor._corpus_trial_chain(NOW, trial_file=trial)
        assert len(chain["success"]) == 0, (name, chain)


def test_the_acted_on_index_reads_the_same_corpus_chain(tmp_path, monkeypatch):
    """The admission gate's acted_on (acted_on_index) and the printed row are one computation."""
    state = tmp_path / "state"
    (state / "partitioned-review").mkdir(parents=True)
    _trial(state / "partitioned-review", [_counted(str(tmp_path / "a.md"), "ca", uplift=["o/r#1"])])
    monkeypatch.setenv("ORCH_STATE_DIR", str(state))
    monkeypatch.setattr(monitor, "_brain", lambda db, since, now: {"edges": [], "errors": []})
    index, _ = monitor.acted_on_index(tmp_path / "brain.db", IN + 60, [CAP])
    assert index == {CAP: 1}
    window, _ = monitor.acted_on_window_index(tmp_path / "brain.db", {CAP: (IN + 1, NOW)})
    assert window == {CAP: 0}


# closer:judge arms partitioned-review drew before the hook was unbound (2026-12-09..2026-12-12).
DEC09, DEC12 = 1796788800, 1797073200  # 2026-12-09T04:00Z, 2026-12-12T12:00Z


def _judge_ledger():
    events = [
        (DEC09, "o/r#1", "invoke"),
        (DEC09 + 600, "o/r#1", "hold"),  # a later offer of the same target: first assignment counts
        (DEC09 + 3600, "o/r#2", "invoke"),
        (DEC12, "o/r#3", "hold"),
        (DEC12 + 60, "o/r#4", "invoke"),  # judge_outcome has no truth yet: assigned, not judged
        (DEC12 + 120, "o/r#5", "invoke"),
    ]
    history = [
        {"timestamp": ts, "metadata": {"lane_hook": "closer:judge", "arm": arm, "target": target}}
        for ts, target, arm in events
    ]
    history.append(  # another hook's arm is not this history
        {
            "timestamp": DEC09,
            "metadata": {"lane_hook": "closer:stall", "arm": "invoke", "target": "x"},
        }
    )
    return {CAP: {"event_history": history}}


@pytest.fixture
def closer_journal(tmp_path, monkeypatch):
    closer = tmp_path / "judge-state" / "closer-core"
    closer.mkdir(parents=True)
    (closer / "outcomes.jsonl").write_text("")
    (closer / "rounds.jsonl").write_text("")
    monkeypatch.setenv("ORCH_STATE_DIR", str(closer.parent))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    return closer


def test_judge_history_reads_the_unbound_hooks_arms_through_judge_outcome(
    monkeypatch, closer_journal
):
    """The 2026-12-09..12 closer:judge arms stay visible beside the corpus row, scored by the hook's
    own reader (lane_hooks.judge_outcome), and are never counted in the row."""
    truth = {"o/r#1": True, "o/r#2": False, "o/r#3": True, "o/r#5": True}
    seen = []

    def reader(target, since):
        seen.append(target)
        return truth.get(target)

    monkeypatch.setitem(lane_hooks.HOOK_OUTCOME_READERS, "closer:judge", lambda: reader)
    history = _REAL_JUDGE_HISTORY(DEC12 + 3 * 86400, ledger=_judge_ledger())
    assert history["reader"] == "lane_hooks.judge_outcome"
    assert (history["first"], history["last"]) == ("2026-12-09", "2026-12-12")
    invoke, hold = history["arms"]["invoke"], history["arms"]["hold"]
    assert (invoke["assigned"], invoke["judged"], invoke["success"]) == (4, 3, 2)
    assert (hold["assigned"], hold["judged"], hold["success"]) == (1, 1, 1)
    assert "x" not in seen
    # Read on the arms' own last day, the latest invoke arm is still maturing, never judged.
    early = _REAL_JUDGE_HISTORY(DEC12 + 3600, ledger=_judge_ledger())["arms"]["invoke"]
    assert (early["judged"], early["maturing"]) == (2, 2)
    line = monitor.format_judge_history(history)
    assert line.startswith("history closer:judge 2026-12-09..2026-12-12 (unbound 2026-12-12; ")
    assert "invoke 2/3 judged (4 assigned, 0 maturing), hold 1/1 judged" in line
    assert line.endswith("not counted in the row")


def test_unread_judge_history_is_unmeasured_never_zero_arms(monkeypatch, closer_journal):
    def broken(*a, **kw):
        raise OSError("closer journal unreadable")

    monkeypatch.setitem(lane_hooks.HOOK_OUTCOME_READERS, "closer:judge", broken)
    history = _REAL_JUDGE_HISTORY(DEC12 + 3 * 86400, ledger=_judge_ledger())
    assert "arms" not in history and "closer journal unreadable" in history["unmeasured"]
    line = monitor.format_judge_history(history)
    assert "unmeasured (" in line and "closer journal unreadable" in line and "0/0" not in line


def test_the_row_prints_its_judge_history_without_counting_it(tmp_path, monkeypatch):
    """BREAK DEMO (2026-12-13): deleting the `format_judge_history(row` call in format_lines, or
    the `counts["judge_history"]` carry in report(), fails this test; both reverted by string."""
    history = {
        "hook": "closer:judge",
        "reader": "lane_hooks.judge_outcome",
        "first": "2026-12-09",
        "last": "2026-12-12",
        "arms": {
            "invoke": {"assigned": 48, "judged": 5, "success": 5, "maturing": 0},
            "hold": {"assigned": 10, "judged": 1, "success": 1, "maturing": 0},
        },
    }
    home = _program(tmp_path, [("D4-verify-merged-a", "done", IN, _d4_table(24))])
    population = monitor._corpus_review_population(
        NOW, home, tmp_path / "no-trial.jsonl", history=history
    )
    row, text = _row(tmp_path, monkeypatch, population)
    assert row["situation_count"] == 1 and row["invocation_count"] == 0
    assert row["acted_on"] == 0 and row["outcome_success"] == 0  # the 5 judge successes stay out
    assert row["judge_history"] == history
    lines = text.splitlines()
    at = next(i for i, ln in enumerate(lines) if ln.startswith(f"  {CAP}: demand 1"))
    assert lines[at + 1] == "    " + monitor.format_judge_history(history)


@pytest.mark.parametrize("journal", ["outcomes", "rounds"])
@pytest.mark.parametrize("unreadable", [False, True], ids=["missing", "directory"])
def test_judge_journal_failure_is_unmeasured(closer_journal, journal, unreadable):
    path = closer_journal / f"{journal}.jsonl"
    path.unlink()
    if unreadable:
        path.mkdir()
    history = _REAL_JUDGE_HISTORY(DEC12 + 3 * 86400, ledger=_judge_ledger())
    assert "arms" not in history
    assert f"closer {journal} journal" in history["unmeasured"]
    assert "unmeasured" in monitor.format_judge_history(history)
    if not unreadable:
        comparison = lane_hooks.compare(
            "closer:judge", CAP, ledger=_judge_ledger(), now=DEC12 + 3 * 86400
        )
        assert comparison["invoke"]["judged"] == 0


@pytest.mark.parametrize("contents", [None, "{broken"], ids=["missing", "malformed"])
def test_live_judge_ledger_failure_is_unmeasured(tmp_path, monkeypatch, closer_journal, contents):
    ledger = tmp_path / "capabilities.json"
    if contents is not None:
        ledger.write_text(contents)
    monkeypatch.setattr(capabilities, "REG", ledger)
    history = _REAL_JUDGE_HISTORY(DEC12 + 3 * 86400)
    assert "arms" not in history and "capability ledger" in history["unmeasured"]
    assert "no arms drawn" not in monitor.format_judge_history(history)


@pytest.mark.parametrize("source", ["open failure", "query failure", "readable"])
def test_judge_sqlite_failure_is_distinct_from_no_match(closer_journal, source):
    (closer_journal / "outcomes.jsonl").write_text(
        json.dumps({"issue": "o/r#1", "ts": DEC09 + 1, "disposition": "met", "pr": 101}) + "\n"
    )
    if source != "open failure":
        with closing(sqlite3.connect(feedback.DB_PATH)) as con:
            if source == "readable":
                con.executescript("""
                    CREATE TABLE runs (run_id TEXT, target TEXT, pr_number INTEGER);
                    CREATE TABLE outcomes (run_id TEXT, merged INTEGER, durability TEXT,
                                           failure_class TEXT);
                    """)
    comparison = lane_hooks.compare(
        "closer:judge", CAP, ledger=_judge_ledger(), now=DEC12 + 3 * 86400
    )
    assert comparison["invoke"]["assigned"] == 4 and comparison["invoke"]["judged"] == 0
    history = _REAL_JUDGE_HISTORY(DEC12 + 3 * 86400, ledger=_judge_ledger())
    if source == "readable":
        assert "unmeasured" not in history
        assert history["arms"]["invoke"] == comparison["invoke"]
    else:
        assert "arms" not in history
        assert f"SQLite {source}" in history["unmeasured"]
        assert "unmeasured" in monitor.format_judge_history(history)


def test_the_real_judge_reader_scores_durable_broken_and_delivered_followups(closer_journal):
    """Through the real lane_hooks.judge_outcome (no reader stubbed): a met PR the Brain judged
    durable is a success, one it judged broke_later a failure, a follow-up delivered by a merged PR
    a success, and a target with no closer row unjudged. Nonzero judged and success, so a strict
    reader returning None for every readable outcome would fail here (CodeRabbit, #1831)."""
    rows = [
        {"issue": "o/r#1", "ts": DEC09 + 10, "disposition": "met", "pr": 101},  # invoke: durable
        {"issue": "o/r#2", "ts": DEC09 + 3610, "disposition": "met", "pr": 102},  # invoke: broke
        {"issue": "o/r#3", "ts": DEC12 + 10, "disposition": "met", "pr": 103},  # hold: durable
        {"issue": "o/r#5", "ts": DEC12 + 130, "disposition": "followup", "rule": "moved to #20"},
        {"issue": "o/r#20", "ts": DEC12 + 7200, "disposition": "met", "pr": 120},
    ]  # o/r#4 (invoke) has no closer row: unjudged
    (closer_journal / "outcomes.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    with closing(sqlite3.connect(feedback.DB_PATH)) as con:
        con.executescript("""
            CREATE TABLE runs (run_id TEXT, target TEXT, pr_number INTEGER);
            CREATE TABLE outcomes (run_id TEXT, merged INTEGER, durability TEXT,
                                   failure_class TEXT);
            """)
        for run, target, pr_number, durability in (
            ("a", "o/r#1", 101, "durable"),
            ("b", "o/r#2", 102, "broke_later"),
            ("c", "o/r#3", 103, "durable"),
        ):
            con.execute("INSERT INTO runs VALUES (?, ?, ?)", (run, target, pr_number))
            con.execute("INSERT INTO outcomes VALUES (?, 1, ?, NULL)", (run, durability))
        con.commit()
    history = _REAL_JUDGE_HISTORY(DEC12 + 3 * 86400, ledger=_judge_ledger())
    assert "unmeasured" not in history, history
    invoke, hold = history["arms"]["invoke"], history["arms"]["hold"]
    assert (invoke["assigned"], invoke["judged"], invoke["success"]) == (4, 3, 2)
    assert (hold["assigned"], hold["judged"], hold["success"]) == (1, 1, 1)
    assert "invoke 2/3 judged (4 assigned, 0 maturing), hold 1/1 judged" in (
        monitor.format_judge_history(history)
    )


def test_empty_judge_ledger_prints_no_arms_without_reading_outcomes(tmp_path, monkeypatch):
    ledger = tmp_path / "capabilities.json"
    monkeypatch.setattr(capabilities, "REG", ledger)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    explicit = _REAL_JUDGE_HISTORY(DEC12 + 3 * 86400, ledger={})
    ledger.write_text(
        json.dumps({"schema_version": capabilities.SCHEMA_VERSION, "capabilities": {}})
    )
    live = _REAL_JUDGE_HISTORY(DEC12 + 3 * 86400)
    assert explicit == live
    assert "no arms drawn" in monitor.format_judge_history(live)


def test_a_staging_abort_is_offered_never_invoked(tmp_path):
    # The first real PRC-1 corpus (2026-12-13) aborted while staging evidence, before any reader
    # ran, and was written `incomplete`, which the chain counts as a review that ran. A staging
    # abort is now `unstaged`; the legacy row has no partition count and reads the same way.
    home = _program(tmp_path, [])
    stage = {
        "surface": pr.RESEARCH_REVIEW_SURFACE,
        "items": 20,
        "ts": IN,
        "reason": "could not stage",
    }
    trial = _trial(
        tmp_path,
        [
            {**stage, "corpus_ref": str(tmp_path / "legacy.md"), "status": "incomplete"},
            {**stage, "corpus_ref": str(tmp_path / "new.md"), "status": "unstaged"},
            # a reader ran and a partition failed: still invoked
            {**_counted(str(tmp_path / "ran.md"), "cr"), "status": "incomplete"},
        ],
    )
    chain = monitor._corpus_review_population(NOW, home, trial)["situation_chain"]
    assert chain["offered"] == 3 and chain["invocation_count"] == 1


def test_a_re_registered_trial_keeps_the_wiring_steps_and_drops_the_old_scoring(
    tmp_path, monkeypatch
):
    """2026-12-16: PRC-2 replaced PRC-1 (#1869) and the row fell back to `not_offered`, although the
    review had been offered, run and completed on a qualifying corpus on 2026-12-13. Offered, invoked
    and usable are wiring facts read from every trial's rows; acted on and success are the current
    trial's scoring only, since an earlier trial's scoring does not stand.
    BREAK DEMO: `_corpus_trial_chain` reading `trial_rows(trial_file)` (the current trial only) fails
    this test on `invocation_count == 1`; reverted by string."""
    assert pr.SECOND_READER_TRIAL != "PRC-0"
    home = _program(tmp_path, [("D4-verify-merged-a", "done", IN, _d4_table(25))])
    ref = str(home / "artifacts" / "D4-verify-merged-a.md")  # the queue's own artifact
    trial = _trial(
        tmp_path,
        [
            # an earlier trial's complete review with a lead-missed defect: wiring only
            {**_counted(ref, "ca", uplift=["stranske/Ready#1"]), "trial": "PRC-0"},
            {
                **_counted(ref, "ca"),
                "trial": "PRC-0",
                "status": "incomplete",
                "partitions_complete": 2,
            },
        ],
    )
    assert pr.trial_rows(trial) == []  # the pass number still reads the current trial only
    assert len(pr.trial_rows(trial, trial=None)) == 2

    population = monitor._corpus_review_population(NOW, home, trial)
    chain = population["situation_chain"]
    assert population["demand"] == 1
    assert (chain["offered"], chain["invocation_count"], population["usable"]) == (1, 1, 1)
    assert (chain["acted_on"], chain["outcome_success"]) == (0, 0)
    assert monitor.corpus_review_acted(NOW, trial_file=trial) == 0
    row, text = _row(tmp_path, monkeypatch, population)
    assert row["first_break"] == "not_acted_on"
    assert "first_break not_offered" not in text and "every trial's record" in text

    # The current trial's own scored corpus is acted on and can succeed beside the old one.
    other = str(tmp_path / "D4-verify-merged-b.md")
    with trial.open("a") as handle:
        handle.write(
            json.dumps(
                {
                    "trial": pr.SECOND_READER_TRIAL,
                    **_counted(other, "cb", uplift=["stranske/Ready#7"]),
                }
            )
            + "\n"
        )
    chain = monitor._corpus_review_population(NOW, home, trial)["situation_chain"]
    assert (chain["invocation_count"], chain["acted_on"], chain["outcome_success"]) == (2, 1, 0)
    _truths(tmp_path, {"stranske/Ready#7": pr.TRUTH_REAL})  # success needs a REAL truth (PRC-4)
    chain = monitor._corpus_review_population(NOW, home, trial)["situation_chain"]
    assert (chain["invocation_count"], chain["acted_on"], chain["outcome_success"]) == (2, 1, 1)


def test_an_unbound_d4_surface_leaves_the_row_and_prints_as_history(tmp_path, monkeypatch):
    """2026-12-19: the owner unbound partitioned-review from research-program:review after PRC-4
    FAILED. While the declared binding is absent, D4 tables leave the demand and the research
    surface's trial rows leave every step (and the acted_on index), printed once as all-time history;
    the audit side keeps counting. BREAK DEMOS, each reverted by string: (1) the `research=` filter
    in `_corpus_review_population` replaced by None fails on the demand (the reviewed D4 corpus
    re-enters it as a situation); (2) `d4=bound`
    replaced by True fails on the demand; (3) `corpus_review_acted` without the filter fails on the
    index."""
    import capability_advisor as ca

    home = _program(
        tmp_path,
        [
            ("D4-verify-merged-a", "done", IN, _d4_table(25)),
            ("D-audit-R--x", "done", IN, "Scorecard: ...\nPhase 3 candidates: 21\n"),
        ],
    )
    ref = str(home / "artifacts" / "D4-verify-merged-a.md")
    trial = _trial(tmp_path, [_counted(ref, "ca", uplift=["stranske/Ready#5"])])
    _truths(tmp_path, {"stranske/Ready#5": pr.TRUTH_REAL})

    bound = monitor._corpus_review_population(NOW, home, trial)
    assert bound["demand"] == 2 and "d4_history" not in bound
    assert (
        bound["situation_chain"]["invocation_count"],
        bound["situation_chain"]["outcome_success"],
    ) == (1, 1)

    monkeypatch.setitem(
        ca.SURFACE_BINDINGS, pr.RESEARCH_REVIEW_SURFACE, {ca.NO_BINDING: "unbound for the test"}
    )
    population = monitor._corpus_review_population(NOW, home, trial)
    chain = population["situation_chain"]
    assert population["demand"] == 1  # the audit round alone
    assert population["demand_scope"] == monitor.CORPUS_DEMAND_SCOPE_RETIRED
    assert (chain["offered"], chain["invocation_count"], population["usable"]) == (0, 0, 0)
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (0, 0, 0)
    assert monitor.corpus_review_acted(NOW, trial_file=trial) == 0
    history = population["d4_history"]
    assert history == {"invoked": 1, "usable": 1, "acted": 1, "outcome": 1, "success": 1}

    row, text = _row(tmp_path, monkeypatch, population)
    assert row["d4_history"] == history and row["outcome_success"] == 0
    lines = text.splitlines()
    at = next(i for i, ln in enumerate(lines) if ln.startswith(f"  {CAP}: demand 1"))
    assert lines[at + 2] == "    " + monitor.format_d4_history(history)
    assert "not counted in the row" in lines[at + 2]

    # An unreadable trial record is unmeasured history, never zero.
    unreadable = tmp_path / "trial-dir.jsonl"
    unreadable.mkdir()
    gone = monitor._corpus_review_population(NOW, home, unreadable)["d4_history"]
    assert "unmeasured" in monitor.format_d4_history(gone)
