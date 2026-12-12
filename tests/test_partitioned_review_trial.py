"""Trial PRC-1 (owner decision 2026-12-12): partitioned-review restarted as a two-reader corpus review,
scored against the lead's sealed disposition. The pass number is `partitioned_review.py trial-status`.
"""

from __future__ import annotations

import json
import os
import time

import pytest

import capability_advisor as ca
import partitioned_review as pr

CAP = "partitioned-review"


def _finding(key, category, disposition, ref="src/app.py:3", etype="current_code"):
    return {
        "item_id": key,
        "assertion_key": key,
        "disposition": disposition,
        "summary": "s",
        "evidence": [{"type": etype, "ref": ref, "observation": "o"}],
        "confidence": "high",
        "recommended_action": None,
    }


def _synthesis(rows, statuses=("complete", "complete"), decisions=None):
    cats = {k: [] for k in pr.CATEGORY_KEYS}
    for key, category, disposition, ref in rows:
        cats[category].append(_finding(key, category, disposition, ref))
    return {
        "partition_statuses": [
            {"partition_id": f"p{i}", "status": s} for i, s in enumerate(statuses)
        ],
        "categories": cats,
        "adjudicator": (
            {"status": "complete", "result": {"decisions": decisions}} if decisions else None
        ),
    }


def _tip(files):
    def lines(group, path):
        if group == "missing/clone":
            raise LookupError(group)
        return files.get(path)

    return lines


D = "confirmed_defects"
OK = "historical_negative_assertions"


def test_uplift_needs_both_witnesses_an_existing_citation_and_a_lead_miss():
    syn = _synthesis(
        [
            ("a", D, "remaining", "src/app.py:3"),  # both witnesses: confirmed, cited, lead missed
            ("a", D, "partial", "`src/app.py:5`"),
            ("b", D, "remaining", "src/app.py:3"),  # lead already has it
            ("b", D, "remaining", "src/app.py:3"),
            ("c", D, "remaining", "src/app.py:3"),  # witnesses disagree, nobody upheld it
            ("c", OK, "satisfied", "src/app.py:3"),
            ("d", D, "remaining", "PR #12 diff"),  # no path citation: not countable
            ("d", D, "remaining", "PR #12 diff"),
        ]
    )
    got = pr.score_trial(syn, {"b"}, _tip({"src/app.py": 10}))
    assert got["review_confirmed"] == ["a", "b", "d"]
    assert got["uplift"] == ["a"]
    assert got["lead_only"] == []
    assert got["fabricated"] == [] and (got["partitions_complete"], got["partitions_total"]) == (
        2,
        2,
    )


def test_an_adjudicated_conflict_counts_and_a_missing_citation_is_a_fabrication():
    syn = _synthesis(
        [
            ("c", D, "remaining", "src/app.py:3"),
            ("c", OK, "satisfied", "src/app.py:3"),
            ("e", D, "remaining", "src/gone.py:1"),
            ("e", D, "remaining", "src/app.py:99"),  # beyond EOF
        ],
        decisions=[{"assertion_key": "c", "decision": "uphold_finding"}],
    )
    got = pr.score_trial(syn, set(), _tip({"src/app.py": 10}))
    assert got["uplift"] == ["c"]
    assert [f["ref"] for f in got["fabricated"]] == ["src/gone.py:1", "src/app.py:99"]


def test_an_unreadable_tip_leaves_the_citation_unchecked_never_counted():
    syn = _synthesis([("a", D, "remaining", "src/app.py:3"), ("a", D, "remaining", "src/app.py:3")])
    got = pr.score_trial(syn, set(), _tip({}), groups={"a": "missing/clone"})
    assert got["uplift"] == [] and got["fabricated"] == [] and got["unchecked_citations"] == 2


@pytest.mark.parametrize(
    "ref,expected",
    [
        ("src/app.py:12", ("src/app.py", 12)),
        ("`tests/test_x.py::test_y`", ("tests/test_x.py", None)),
        ("docs/a.md:3-9", ("docs/a.md", 3)),
        ("https://github.com/o/r/pull/1", None),
        ("PR #12", None),
        ("/abs/path.py:1", None),
    ],
)
def test_cited_path_takes_only_repo_relative_paths(ref, expected):
    assert pr.cited_path(ref) == expected


def _row(b=0, c=0, fabricated=(), complete=2, total=2, status="scored"):
    return {
        "trial": pr.TRIAL_ID,
        "status": status,
        "uplift": [f"b{i}" for i in range(b)],
        "lead_only": [f"c{i}" for i in range(c)],
        "fabricated": list(fabricated),
        "partitions_complete": complete,
        "partitions_total": total,
    }


def test_the_pre_registered_sign_test():
    s = pr.trial_status
    assert (pr.TRIAL_DISCORDANT, pr.TRIAL_PASS_B) == (28, 19)
    assert s([], today="2026-12-12")["verdict"] is None
    # A date is only a stop rule: it reports the count, never a verdict.
    late = s([_row(b=3, c=2)], today="2027-03-01")
    assert late["verdict"] is None
    assert late["never_arrived"] == "condition never arrived: 5 of 28"
    assert s([_row(b=10), _row(b=9)])["verdict"] == "PASS"  # curtailed: certain at 28
    assert s([_row(b=18, c=9)])["verdict"] is None  # 27 discordant, still open
    assert s([_row(b=18, c=10)])["verdict"] == "FAIL"  # 19 is out of reach within 28
    assert s([_row(b=5, c=10)])["verdict"] == "FAIL"  # curtailed at 15: b cannot reach 19
    assert s([_row(b=5, c=3)])["verdict"] is None
    assert s([_row(b=19, fabricated=[{"ref": "x"}])])["verdict"] == "FAIL"
    # An incomplete corpus, a corpus never run and a too-small one never count.
    got = s([_row(b=19, complete=1), _row(status="not_offered"), _row(status="too_small")])
    assert (got["verdict"], got["counted"], got["qualifying_seen"], got["scored"]) == (
        None,
        0,
        2,
        1,
    )
    assert "discordant 0 of 28" in pr.format_trial_status(got)
    # Break demo (2026-12-12): with the `c > TRIAL_DISCORDANT - TRIAL_PASS_B` curtailment removed,
    # `_row(b=5, c=10)` stayed pending although b could no longer reach 19 (`b=18, c=10` alone did
    # not catch it: 28 discordant ends the trial anyway).


def _d4(n, verified=None):
    head = "| Repo | PR | Issue | Verdict | Unmet | Follow-up |\n|---|---|---|---|---|---|\n"
    rows = []
    for i in range(n):
        verdict = "VERIFIED" if verified is None or i in verified else "PARTIAL"
        rows.append(
            f"| `stranske/R` | [#{i}](https://github.com/stranske/R/pull/{i}) | "
            f"[#{100 + i}](https://github.com/stranske/R/issues/{100 + i}) | **{verdict}** | x | None |"
        )
    return head + "\n".join(rows) + "\n"


def test_d4_items_and_corpus_never_carry_the_lead_verdict():
    items = pr.d4_items(_d4(3, verified={0}))
    assert [(i["key"], i["verdict"]) for i in items] == [
        ("stranske/R#0", "VERIFIED"),
        ("stranske/R#1", "PARTIAL"),
        ("stranske/R#2", "PARTIAL"),
    ]
    corpus = pr.d4_corpus(items, "prc1-x")
    assert pr.validate_corpus(corpus) == []
    blob = json.dumps(corpus)
    assert "VERIFIED" not in blob and "PARTIAL" not in blob


def _answer(offered=True):
    return {
        "experiment_id": "advice:t",
        "capabilities": [{"capability_id": CAP, "bound": offered}],
    }


def _stub_offload(defect_keys):
    """A witness answers every item: defect for `defect_keys`, satisfied otherwise."""

    def offload(agent, prompt, *, cwd, timeout, isolate, research_round=None, **kw):
        if "adjudicat" in prompt[:400].lower():
            return {"exit": 1, "error": "no adjudication in this stub", "agent": agent}
        payload = json.loads(prompt.split("Partition payload:\n", 1)[1].split("\n\nRequired", 1)[0])
        part = payload["partition"]
        cats = {k: [] for k in pr.CATEGORY_KEYS}
        for item in part["items"]:
            key = item["assertion_key"]
            if key in defect_keys:
                cats[D].append({**_finding(key, D, "remaining"), "item_id": item["item_id"]})
            else:
                cats[OK].append({**_finding(key, OK, "satisfied"), "item_id": item["item_id"]})
        result = {
            "schema_version": pr.SCHEMA_VERSION,
            "review_id": payload["review_id"],
            "partition_id": part["partition_id"],
            "partition_digest": part["partition_digest"],
            "categories": cats,
            "summary": "s",
        }
        return {
            "exit": 0,
            "output": json.dumps(result),
            "agent": agent,
            "run_id": f"r-{agent}",
            "log": "/dev/null",
        }

    return offload


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(pr, "_capability_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(pr, "register_review_round", lambda *a, **k: {"round_id": None})
    return tmp_path


def test_research_trial_end_to_end_counts_only_what_the_lead_missed(isolated):
    art = isolated / "D4-verify-merged-2026-12-13T02.md"
    art.write_text(_d4(20, verified=set(range(18))))  # lead flags #18 and #19
    defects = {"stranske/R#3", "stranske/R#18"}  # #3 is a lead miss, #18 the lead has
    row = pr.research_trial(
        art,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["codex", "cursor"], None),
        tip_lines=_tip({"src/app.py": 10}),
        offload_fn=_stub_offload(defects),
    )
    assert row["status"] == "scored" and row["items"] == 20
    assert (row["partitions_complete"], row["partitions_total"]) == (4, 4)  # 2 parts x 2 witnesses
    assert row["uplift"] == ["stranske/R#3"] and row["fabricated"] == []
    # #19: the lead flagged it, both witnesses disposed it satisfied -> c.
    assert row["lead_only"] == ["stranske/R#19"]
    status = pr.trial_status()
    assert (status["counted"], status["uplift"], status["lead_only"]) == (1, 1, 1)
    again = pr.research_trial(art, clones=isolated, advise=lambda *a, **k: _answer())
    assert again["status"] == "already_recorded"


def test_research_trial_spends_nothing_when_small_unoffered_short_of_witnesses_or_decided(isolated):
    small = isolated / "small.md"
    small.write_text(_d4(5))
    boom = lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not run"))  # noqa: E731
    assert pr.research_trial(small, clones=isolated, advise=boom)["status"] == "too_small"
    big = isolated / "big.md"
    big.write_text(_d4(20))
    got = pr.research_trial(
        big, clones=isolated, advise=lambda *a, **k: _answer(False), offload_fn=boom
    )
    assert got["status"] == "not_offered"
    big2 = isolated / "big2.md"
    big2.write_text(_d4(21))
    got = pr.research_trial(
        big2,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["codex"], None),
        offload_fn=boom,
    )
    assert got["status"] == "no_witnesses"
    pr.append_trial_row(
        {
            "status": "scored",
            "uplift": [f"k{i}" for i in range(19)],
            "fabricated": [],
            "partitions_complete": 2,
            "partitions_total": 2,
        }
    )
    big3 = isolated / "big3.md"
    big3.write_text(_d4(22))
    assert pr.research_trial(big3, clones=isolated, advise=boom)["status"] == "trial_decided"


def test_score_lead_file_refuses_a_lead_written_after_the_synthesis(isolated):
    syn = _synthesis([(f"k{i}", OK, "satisfied", "src/app.py:1") for i in range(20)])
    synth = isolated / "synth.json"
    lead = isolated / "lead.json"
    lead.write_text(json.dumps({"defects": []}))
    synth.write_text(json.dumps(syn))
    old = time.time() - 60
    os.utime(lead, (old, old))
    root = isolated / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("x\n")
    ok = pr.score_lead_file(
        synthesis_path=synth,
        lead_path=lead,
        repo_root=root,
        surface="repo-audit:phase-3",
        corpus_ref="audit-x",
    )
    assert ok["status"] == "scored" and ok["uplift"] == []
    os.utime(lead, (time.time() + 60, time.time() + 60))
    late = pr.score_lead_file(
        synthesis_path=synth,
        lead_path=lead,
        repo_root=root,
        surface="repo-audit:phase-3",
        corpus_ref="audit-y",
    )
    assert late["status"] == "unsealed"


def test_both_corpus_surfaces_offer_it_and_each_is_consulted():
    for surface in ("repo-audit:phase-3", "research-program:review"):
        assert CAP in ca.binding_for(surface), surface
    sites = ca.consulting_surfaces()
    assert "research-program:review" in sites["reached"]
    assert "research-program:review" in sites["verified"]  # this module names the literal
    assert pr.RESEARCH_REVIEW_SURFACE == "research-program:review"
    assert CAP not in ca.binding_for("closer:judge")
