"""Trials PRC-1 (owner decision 2026-12-12), PRC-2 (2026-12-15, the citation coordinate redirect) and
PRC-3 (2026-12-17: the review checks its own citations, one evidence standard, muse not a seat):
partitioned-review restarted as a two-reader corpus review, scored against the lead's sealed disposition.
The pass number is `partitioned_review.py trial-status`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import pytest

import capability_advisor as ca
import dispatcher
import lane_hooks
import partitioned_review as pr
import storage_lifecycle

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
    adjudicator = None
    if decisions is not None:
        adjudicator = {"status": "complete", "errors": [], "result": {"decisions": decisions}}
    conflicts = []
    by_key: dict[str, set] = {}
    for key, category, disposition, _ref in rows:
        by_key.setdefault(key, set()).add((category, disposition))
    for key, signatures in by_key.items():
        if len(signatures) > 1:
            conflicts.append({"assertion_key": key})
    return {
        "partition_statuses": [
            {"partition_id": f"p{i}", "status": s} for i, s in enumerate(statuses)
        ],
        "categories": cats,
        "adjudication": {"conflicts": conflicts, "unresolved_design_dispositions": []},
        "adjudicator": adjudicator,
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
            ("a", D, "remaining", "`src/app.py:5`"),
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


def _row(b=0, c=0, fabricated=(), complete=2, total=2, status="scored", corpus_id="c0"):
    return {
        "trial": pr.SECOND_READER_TRIAL,
        "status": status,
        "corpus_id": corpus_id,
        "uplift": [f"{corpus_id}-b{i}" for i in range(b)],
        "lead_only": [f"{corpus_id}-c{i}" for i in range(c)],
        "fabricated": list(fabricated),
        "partitions_complete": complete,
        "partitions_total": total,
    }


def _d4_unit_row(keys, *, items=20, corpus_id="d4"):
    """A counted research-program corpus of the D4 trial whose review-only findings are `keys`."""
    return {
        "trial": pr.SECOND_READER_TRIAL,
        "status": "scored",
        "surface": pr.RESEARCH_REVIEW_SURFACE,
        "corpus_id": corpus_id,
        "items": items,
        "uplift": list(keys),
        "lead_only": [],
        "item_order": list(keys),
        "fabricated": [],
        "partitions_complete": 2,
        "partitions_total": 2,
    }


def _write_truths(truths):
    path = pr.second_reader_truth_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        for key, truth in truths.items():
            row = {"trial": pr.SECOND_READER_TRIAL, "rule": pr.SECOND_READER_RULE, "truth": truth}
            handle.write(json.dumps({**row, "unit": pr._canonical_d4_key(key)}) + "\n")


def _clear_trial_terminal(tmp_path):
    path = pr.trial_terminal_path()
    assert path.parent == tmp_path / "state" / "partitioned-review"
    if path.exists():
        path.unlink()


def test_the_pre_registered_sign_test(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    s = pr.discordance_status  # PRC-1..3's replacement bar; under PRC-4 it describes, never decides
    assert (pr.TRIAL_DISCORDANT, pr.TRIAL_PASS_B) == (28, 19)
    assert s([], today="2026-12-12")["verdict"] is None
    # A date is only a stop rule: it reports the count, never a verdict.
    late = s([_row(b=3, c=2)], today="2027-03-01")
    assert late["verdict"] is None
    assert late["never_arrived"] == "condition never arrived: 5 of 28"
    _clear_trial_terminal(tmp_path)
    assert s([_row(b=10, corpus_id="a"), _row(b=9, corpus_id="b")])["verdict"] == "PASS"
    _clear_trial_terminal(tmp_path)
    assert s([_row(b=18, c=9)])["verdict"] is None  # 27 discordant, still open
    _clear_trial_terminal(tmp_path)
    assert s([_row(b=18, c=10)])["verdict"] == "FAIL"  # 19 is out of reach within 28
    _clear_trial_terminal(tmp_path)
    assert s([_row(b=5, c=10)])["verdict"] == "FAIL"  # curtailed at 15: b cannot reach 19
    _clear_trial_terminal(tmp_path)
    assert s([_row(b=5, c=3)])["verdict"] is None
    _clear_trial_terminal(tmp_path)
    assert s([_row(b=19, fabricated=[{"ref": "x"}])])["verdict"] == "FAIL"
    # An incomplete corpus, a corpus never run and a too-small one never count.
    _clear_trial_terminal(tmp_path)
    got = s([_row(b=19, complete=1), _row(status="not_offered"), _row(status="too_small")])
    assert (got["verdict"], got["counted"], got["qualifying_seen"], got["scored"]) == (
        None,
        0,
        2,
        1,
    )
    assert got["discordant"] == 0
    # Break demo (2026-12-12): with the `c > TRIAL_DISCORDANT - TRIAL_PASS_B` curtailment removed,
    # `_row(b=5, c=10)` stayed pending although b could no longer reach 19 (`b=18, c=10` alone did
    # not catch it: 28 discordant ends the trial anyway).


def _d4(n, verified=None, start=0):
    head = "| Repo | PR | Issue | Verdict | Unmet | Follow-up |\n|---|---|---|---|---|---|\n"
    rows = []
    for i in range(start, start + n):
        verdict = "VERIFIED" if verified is None or i in verified else "PARTIAL"
        rows.append(
            f"| `stranske/R` | [#{i}](https://github.com/stranske/R/pull/{i}) | "
            f"[#{100 + i}](https://github.com/stranske/R/issues/{100 + i}) | **{verdict}** | x | None |"
        )
    return head + "\n".join(rows) + "\n"


def _d4_no_issue_url(n, verified=None, start=0):
    head = "| Repo | PR | Issue | Verdict | Unmet | Follow-up |\n|---|---|---|---|---|---|\n"
    rows = []
    for i in range(start, start + n):
        verdict = "VERIFIED" if verified is None or i in verified else "PARTIAL"
        rows.append(
            f"| `stranske/R` | [#{i}](https://github.com/stranske/R/pull/{i}) | "
            f"| **{verdict}** | x | None |"
        )
    return head + "\n".join(rows) + "\n"


def _d4_item(key: str, *, issue_url: str = "") -> dict[str, str]:
    repo, number = key.split("#")
    return {
        "key": key,
        "repo": repo,
        "pr_url": f"https://github.com/{repo}/pull/{number}",
        "issue_url": issue_url,
        "verdict": "VERIFIED",
    }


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


def _stub_offload(defect_keys, refs=None):
    """A witness answers every item: defect for `defect_keys`, satisfied otherwise. `refs` maps an
    assertion key to the citation its defect finding carries (default src/app.py:3)."""

    def offload(agent, prompt, *, cwd, timeout, isolate, research_round=None, **kw):
        if "adjudicat" in prompt[:400].lower():
            return {"exit": 1, "error": "no adjudication in this stub", "agent": agent}
        payload = json.loads(prompt.split("Partition payload:\n", 1)[1].split("\n\nRequired", 1)[0])
        part = payload["partition"]
        cats = {k: [] for k in pr.CATEGORY_KEYS}
        for item in part["items"]:
            key = item["assertion_key"]
            if key in defect_keys:
                ref = (refs or {}).get(key, "src/app.py:3")
                cats[D].append({**_finding(key, D, "remaining", ref), "item_id": item["item_id"]})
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
    state = tmp_path / "state"
    monkeypatch.setenv("ORCH_STATE_DIR", str(state))
    state.mkdir(parents=True, exist_ok=True)
    for name in ("corpus-trial-terminal.json", "corpus-trials.jsonl"):
        path = state / "partitioned-review" / name
        if path.exists():
            path.unlink()
    monkeypatch.setattr(pr, "_capability_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(pr, "register_review_round", lambda *a, **k: {"round_id": None})
    monkeypatch.setattr(
        pr,
        "_read_d4_github",
        lambda kind, command, number, *_: (
            f"diff for PR {number}"
            if (kind, command) == ("pr", "diff")
            else json.dumps({"body": f"criteria for issue {number}"})
        ),
        raising=False,
    )
    return tmp_path


def test_research_trial_end_to_end_counts_only_what_the_lead_missed(isolated):
    art = isolated / "D4-verify-merged-2026-12-13T02.md"
    art.write_text(_d4(20, verified=set(range(18))))  # lead flags #18 and #19
    defects = {"stranske/R#3", "stranske/R#18"}  # #3 is a lead miss, #18 the lead has
    witness = _stub_offload(defects)

    def inspect_local_evidence(agent, prompt, **kwargs):
        evidence_dir = Path(re.search(r"Read the local evidence at (.+?) using", prompt)[1])
        assert evidence_dir != Path(kwargs["cwd"])
        item = evidence_dir / "stranske/R#3"
        assert (item / "pr.diff").read_text() == "diff for PR 3"
        assert json.loads((item / "issue.json").read_text())["body"] == "criteria for issue 103"
        assert "gh pr diff" not in prompt and "gh issue view" not in prompt
        return witness(agent, prompt, **kwargs)

    row = pr.research_trial(
        art,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["codex", "cursor"], "claude"),
        citation_lines=_tip({"src/app.py": 10}),
        offload_fn=inspect_local_evidence,
    )
    assert row["status"] == "scored" and row["items"] == 20
    assert row["item_order"] == sorted(f"stranske/R#{i}" for i in range(20))
    assert (row["partitions_complete"], row["partitions_total"]) == (4, 4)  # 2 parts x 2 witnesses
    assert row["uplift"] == ["stranske/R#3"] and row["fabricated"] == []
    # #19: the lead flagged it, both witnesses disposed it satisfied -> c.
    assert row["lead_only"] == ["stranske/R#19"]
    status = pr.second_reader_trial_status()
    assert (status["counted"], status["uplift"], status["lead_only"]) == (1, 1, 1)
    again = pr.research_trial(art, clones=isolated, advise=lambda *a, **k: _answer())
    assert again["status"] == "already_recorded"


def test_research_trial_missing_local_evidence_refuses_dispatch(isolated, monkeypatch):
    artifact = isolated / "D4-verify-merged.md"
    artifact.write_text(_d4(20), encoding="utf-8")

    def unavailable(*args):
        raise subprocess.CalledProcessError(1, ["gh", *args])

    def unexpected_offload(*args, **kwargs):
        pytest.fail("D4 dispatched without local evidence")

    monkeypatch.setattr(pr, "_read_d4_github", unavailable)
    row = pr.research_trial(
        artifact,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["codex", "cursor"], "claude"),
        offload_fn=unexpected_offload,
    )
    assert row["status"] == "unstaged"  # no reader ran: offered, never invoked
    assert "could not stage D4 evidence for stranske/R#0" in row["reason"]


def test_stage_d4_evidence_resolves_single_linked_issue(isolated, monkeypatch):
    evidence_dir = isolated / "evidence"
    evidence_dir.mkdir()
    item = _d4_item("stranske/R#5")

    def gh_read(*args: str) -> str:
        if args[:6] == ("pr", "view", "5", "-R", "stranske/R", "--json"):
            return json.dumps(
                {"closingIssuesReferences": [{"url": "https://github.com/stranske/R/issues/105"}]}
            )
        if args[:4] == ("pr", "diff", "5", "-R"):
            return "diff for PR 5"
        if args[:2] == ("issue", "view"):
            return json.dumps({"title": "t", "body": "criteria for issue 105"})
        raise AssertionError(args)

    monkeypatch.setattr(pr, "_read_d4_github", gh_read)
    pr._stage_d4_evidence([item], evidence_dir)
    item_dir = evidence_dir / "stranske/R#5"
    assert item_dir.is_dir()
    assert (item_dir / "pr.diff").read_text(encoding="utf-8") == "diff for PR 5"
    assert json.loads((item_dir / "issue.json").read_text(encoding="utf-8"))["body"] == (
        "criteria for issue 105"
    )


@pytest.mark.parametrize(
    "refs",
    [
        [],
        [
            {"url": "https://github.com/stranske/R/issues/1"},
            {"url": "https://github.com/stranske/R/issues/2"},
        ],
        [{"url": "https://github.com/stranske/collab-admin/issues/1"}],
    ],
)
def test_stage_d4_evidence_without_one_eligible_issue_judges_the_prs_own_body(
    isolated, monkeypatch, refs
):
    # Trend_Model_Project#6301 (2026-12-10 table) closes no issue; its lead verified it against the
    # PR's own body. Such a row used to abort the whole corpus before any reader ran.
    evidence_dir = isolated / "evidence"
    evidence_dir.mkdir()
    item = _d4_item("stranske/R#7")

    def gh_read(*args: str) -> str:
        if args == ("pr", "view", "7", "-R", "stranske/R", "--json", "closingIssuesReferences"):
            return json.dumps({"closingIssuesReferences": refs})
        if args[:4] == ("pr", "diff", "7", "-R"):
            return "diff for PR 7"
        if args == ("pr", "view", "7", "-R", "stranske/R", "--json", "title,body"):
            return json.dumps({"title": "t", "body": "## Change\nthe PR's own contract"})
        raise AssertionError(args)  # never reads an issue, least of all a collab-admin one

    monkeypatch.setattr(pr, "_read_d4_github", gh_read)
    pr._stage_d4_evidence([item], evidence_dir)
    item_dir = evidence_dir / "stranske/R#7"
    assert (item_dir / "pr.diff").read_text(encoding="utf-8") == "diff for PR 7"
    assert not (item_dir / "issue.json").exists()
    assert "own contract" in json.loads((item_dir / "pr.json").read_text(encoding="utf-8"))["body"]


def test_research_trial_reviews_a_corpus_whose_prs_close_no_issue(isolated, monkeypatch):
    artifact = isolated / "D4-no-issue-url.md"
    artifact.write_text(_d4_no_issue_url(20), encoding="utf-8")

    def gh_read(*args: str) -> str:
        if args[-1] == "closingIssuesReferences":
            return json.dumps({"closingIssuesReferences": []})
        if args[:2] == ("pr", "diff"):
            return f"diff for PR {args[2]}"
        if args[:2] == ("pr", "view") and args[-1] == "title,body":
            return json.dumps({"title": "t", "body": f"contract of PR {args[2]}"})
        raise AssertionError(args)

    monkeypatch.setattr(pr, "_read_d4_github", gh_read)
    witness = _stub_offload(set())
    seen: list[str] = []

    def inspect(agent, prompt, **kwargs):
        evidence_dir = Path(re.search(r"Read the local evidence at (.+?) using", prompt)[1])
        item = evidence_dir / "stranske/R#0"
        seen.append(json.loads((item / "pr.json").read_text())["body"])
        assert "pr.json" in prompt
        return witness(agent, prompt, **kwargs)

    row = pr.research_trial(
        artifact,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["codex", "cursor"], "claude"),
        citation_lines=_tip({"src/app.py": 10}),
        offload_fn=inspect,
    )
    assert row["status"] == "scored" and row["items"] == 20
    assert seen and set(seen) == {"contract of PR 0"}


def test_research_trial_unreadable_pr_leaves_unstaged_without_dispatch(isolated, monkeypatch):
    artifact = isolated / "D4-no-issue-url.md"
    artifact.write_text(_d4_no_issue_url(20), encoding="utf-8")

    def gh_read(*args: str) -> str:
        if args[-1] == "closingIssuesReferences":
            return json.dumps({"closingIssuesReferences": []})
        raise subprocess.CalledProcessError(1, ["gh", *args])

    def unexpected_offload(*args, **kwargs):
        pytest.fail("D4 dispatched without the PR's evidence")

    monkeypatch.setattr(pr, "_read_d4_github", gh_read)
    row = pr.research_trial(
        artifact,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["codex", "cursor"], "claude"),
        offload_fn=unexpected_offload,
    )
    assert row["status"] == "unstaged"
    assert "could not stage D4 evidence for stranske/R#0" in row["reason"]


def test_research_trial_write_boundary_refuses_when_tmpdir_overlaps_cursor_runtime(
    isolated, monkeypatch
):
    import adapters

    runtime = isolated / "agent-runtime"
    cursor_root = runtime / "cursor"
    cursor_root.mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(cursor_root))
    monkeypatch.setattr(adapters, "AGENT_RUNTIME", runtime)
    with tempfile.TemporaryDirectory(prefix="d4-evidence-", dir=str(cursor_root)) as evidence:
        evidence_dir = Path(evidence).resolve()
        assert evidence_dir.is_relative_to(cursor_root.resolve())
        boundary = pr.diff_review_boundary("cursor")
        boundary["protect"].extend([str(evidence_dir)])
        with tempfile.TemporaryDirectory(prefix="d4-review-", dir=str(cursor_root)) as scratch:
            with pytest.raises(adapters.WorkspaceRefused, match="lies under writable grant"):
                adapters.write_boundary_roots(
                    boundary["protect"],
                    boundary["allow"],
                    scratch,
                    agent="cursor",
                )


@pytest.mark.parametrize("role", ["witness", "adjudicator"])
def test_research_trial_write_boundary_refuses_launch(isolated, monkeypatch, role):
    artifact = isolated / "artifacts" / "D4-verify-merged.md"
    artifact.parent.mkdir()
    artifact.write_text(_d4(20), encoding="utf-8")
    missing_sandbox = isolated / "missing-sandbox-exec"
    _tempfile = tempfile.TemporaryDirectory

    def _d4_scratch_tempdir(*args, **kwargs):
        prefix = kwargs.get("prefix") or (args[0] if args else None)
        if prefix and str(prefix).startswith("d4-"):
            kwargs = {**kwargs, "dir": "/tmp"}
        return _tempfile(*args, **kwargs)

    monkeypatch.setattr(tempfile, "TemporaryDirectory", _d4_scratch_tempdir)
    monkeypatch.setattr(pr.tempfile, "TemporaryDirectory", _d4_scratch_tempdir)
    safe_runtime = Path(f"/tmp/orch-d4-agent-rt-{os.getpid()}")
    safe_runtime.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(dispatcher.adapters, "AGENT_RUNTIME", safe_runtime)
    monkeypatch.setattr(dispatcher.adapters, "SANDBOX_EXEC", str(missing_sandbox))
    monkeypatch.setattr(pr, "CURSOR_VERSIONS", isolated / "cursor-versions")
    monkeypatch.setattr(storage_lifecycle, "owned_agent_tmpdir", lambda _agent: None)
    monkeypatch.delenv("ORCH_OFFLOAD_DISABLED", raising=False)
    monkeypatch.setattr(dispatcher, "shed_hold", lambda _agent: None)
    monkeypatch.setattr(dispatcher, "_capability_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(dispatcher, "_offload_prompt", lambda prompt, *a: prompt)
    monkeypatch.setattr(dispatcher, "_select_offload_profile", lambda *a: None)

    def unexpected_command(*args, **kwargs):
        pytest.fail(f"D4 {role} reached command construction without sandbox enforcement")

    monkeypatch.setattr(dispatcher.adapters, "build_command", unexpected_command)
    cursor_calls = []
    witnesses = ["codex", "cursor"] if role == "witness" else ["codex", "claude"]
    adjudicator = "claude" if role == "witness" else "cursor"
    agrees = _stub_offload(set())
    disagrees = _stub_offload({"stranske/R#0"})
    real_offload = dispatcher.offload

    def offload(agent, prompt, **kwargs):
        if agent == "cursor":
            response = real_offload(agent, prompt, **kwargs)
            evidence_dir = Path(re.search(r"Read the local evidence at (.+?) using", prompt)[1])
            assert (evidence_dir / "stranske/R#0" / "pr.diff").is_file()
            cursor_calls.append((kwargs, response, evidence_dir))
            return response
        return (disagrees if agent == "claude" else agrees)(agent, prompt, **kwargs)

    monkeypatch.setattr(dispatcher, "offload", offload)
    clones = isolated / "clones"
    trial_file = isolated / "ledger" / "custom.jsonl" if role == "adjudicator" else None
    row = pr.research_trial(
        artifact,
        clones=clones,
        trial_file=trial_file,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (witnesses, adjudicator),
        citation_lines=_tip({"src/app.py": 10}),
    )

    assert row["status"] == "incomplete"
    synthesis_path = Path(row["synthesis"])
    synthesis = json.loads(synthesis_path.read_text(encoding="utf-8"))
    for call, response, evidence_dir in cursor_calls:
        protected = call["write_boundary"]["protect"]
        assert str(Path.home()) in protected
        assert str(pr.trial_dir()) in protected
        assert str(artifact.parent) in protected
        assert str(clones) in protected
        assert str(evidence_dir) in protected
        if trial_file is not None:
            assert str(trial_file) in protected
        assert not Path(call["cwd"]).is_relative_to(pr.trial_dir())
        assert response["exit"] == 2
        assert response["run_id"] is None
        assert str(missing_sandbox) in response["error"]
    if role == "witness":
        # 2 cursor partitions, refused again by the one resume pass (a refusal never launches)
        assert len(cursor_calls) == 2 * pr.TRIAL_RUN_PASSES
        assert synthesis["coverage_status"] == "incomplete"
        assert synthesis["adjudicator"]["status"] == "skipped_incomplete_coverage"
    else:
        assert len(cursor_calls) == 1
        assert synthesis["coverage_status"] == "complete"
        assert synthesis["adjudication"]["status"] == "needed"
        assert synthesis["adjudicator"]["status"] == "failed"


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
    # PRC-4 decided by its own walk (no terminal file): six review-only findings judged not real.
    keys = [f"stranske/R#{i}" for i in range(6)]
    pr.append_trial_row(_d4_unit_row(keys))
    _write_truths({k: pr.TRUTH_NOT_REAL for k in keys})
    assert pr.second_reader_trial_status()["verdict"] == "FAIL"
    big3 = isolated / "big3.md"
    big3.write_text(_d4(22))
    assert pr.research_trial(big3, clones=isolated, advise=boom)["status"] == "trial_decided"


def _sealed_audit(root, defects=(), review_defects=()):
    lead = root / "lead.json"
    lead.write_text(json.dumps({"defects": list(defects)}))
    corpus = pr.d4_corpus(pr.d4_items(_d4(20)), "audit")
    plan = pr.partition_corpus(
        corpus,
        overlap=2,
        witness_agents=["codex", "cursor"],
        lead_sha256=hashlib.sha256(lead.read_bytes()).hexdigest(),
    )
    plan_path = root / "plan.json"
    plan_path.write_text(json.dumps(plan))
    results = root / "results"
    pr.run_plan(
        plan,
        agent="codex",
        cwd=root,
        results_dir=results,
        offload_fn=_stub_offload(set(review_defects)),
    )
    synthesis = root / "synthesis.json"
    synthesis.write_text(json.dumps(pr.synthesize_results(plan, results_dir=results)))
    (root / "src").mkdir()
    (root / "src/app.py").write_text("x\n" * 3)
    return {
        "synthesis_path": synthesis,
        "plan_path": plan_path,
        "lead_path": lead,
        "repo_root": root,
        "repository": "stranske/audit",
        "surface": "repo-audit:phase-3",
        "corpus_ref": "audit-x",
    }


def test_score_lead_file_refuses_edited_lead_even_with_earlier_mtime(isolated):
    paths = _sealed_audit(isolated)
    lead = paths["lead_path"]
    old = lead.stat().st_mtime
    lead.write_text(json.dumps({"defects": ["stranske/R#3"]}))
    os.utime(lead, (old, old))
    assert pr.score_lead_file(**paths)["status"] == "unsealed"
    lead.write_text(json.dumps({"defects": []}))
    assert pr.score_lead_file(**paths)["status"] == "scored"


def test_the_audit_surface_offers_it_and_the_d4_surface_no_longer_does():
    """The owner unbound research-program:review on 2026-12-19 after PRC-4 FAILED; the consult site
    stays because research_trial still consults it, and a consult there offers nothing."""
    assert CAP in ca.binding_for("repo-audit:phase-3")
    assert CAP not in ca.SURFACE_BINDINGS["research-program:review"]
    assert ca.NO_BINDING in ca.SURFACE_BINDINGS["research-program:review"]
    sites = ca.consulting_surfaces()
    assert "research-program:review" in sites["reached"]
    assert "research-program:review" in sites["verified"]  # this module names the literal
    assert pr.RESEARCH_REVIEW_SURFACE == "research-program:review"
    assert CAP not in ca.binding_for("closer:judge")


def test_mixed_present_and_unchecked_citations_never_uplift():
    syn = _synthesis(
        [
            (
                "a",
                D,
                "remaining",
                "src/app.py:3",
            ),
            ("a", D, "remaining", "src/missing.py:1"),
        ]
    )

    def lines(group, path):
        if path == "src/missing.py":
            raise LookupError("no clone")
        return 10

    got = pr.score_trial(syn, set(), lines)
    assert got["uplift"] == []
    assert got["unchecked_citations"] == 1
    assert got["tip_read_failures"] == 1


def test_conflict_without_adjudicator_does_not_count():
    syn = _synthesis(
        [("c", D, "remaining", "src/app.py:3"), ("c", OK, "satisfied", "src/app.py:3")],
        decisions=None,
    )
    got = pr.score_trial(syn, set(), _tip({"src/app.py": 10}))
    assert got["uplift"] == [] and "c" not in pr.review_confirmed(syn)


def test_discordances_dedupe_repeated_d4_pr_across_artifacts(isolated):
    def run(name, text, defects):
        artifact = isolated / name
        artifact.write_text(text)
        return pr.research_trial(
            artifact,
            clones=isolated,
            advise=lambda *a, **k: _answer(),
            witnesses=lambda: (["codex", "cursor"], "claude"),
            citation_lines=_tip({"src/app.py": 10}),
            offload_fn=_stub_offload(defects),
        )

    assert run("a.md", _d4(20), {"stranske/R#3"})["uplift"] == ["stranske/R#3"]
    second = _d4(20, start=3).replace("stranske/R", "STRANSKE/r")
    assert run("b.md", second, {"STRANSKE/r#3", "STRANSKE/r#22"})["status"] == "scored"
    assert pr.second_reader_trial_status()["uplift"] == 2


def test_mixed_batch_crossing_item_28_keeps_plan_order(isolated):
    first = _row(b=18, c=9, corpus_id="first")
    mixed = {
        **_row(corpus_id="mixed"),
        "item_order": ["first-c", "later-b"],
        "uplift": ["later-b"],
        "lead_only": ["first-c"],
    }
    status = pr.discordance_status([first, mixed])
    assert (status["uplift"], status["lead_only"], status["verdict"]) == (18, 10, "FAIL")


def test_terminal_status_and_own_situation_are_read_only(isolated):
    keys = [f"stranske/R#{i}" for i in range(20)]
    pr.append_trial_row(_d4_unit_row(keys, items=20))
    _write_truths({k: pr.TRUTH_REAL for k in keys})
    assert pr.second_reader_trial_status()["verdict"] == "PASS"
    lane_hooks.OWN_SITUATION[CAP]()
    assert not pr.trial_terminal_path().exists()


def test_fabricated_adjudicator_citation_fails_trial(isolated):
    syn = _synthesis(
        [("c", D, "remaining", "src/app.py:3"), ("c", OK, "satisfied", "src/app.py:3")],
        decisions=[
            {"assertion_key": "c", "decision": "uphold_finding", "evidence_refs": ["src/app.py:99"]}
        ],
    )
    scored = pr.score_trial(syn, set(), _tip({"src/app.py": 10}))
    assert scored["uplift"] == []
    assert scored["fabricated"] == [{"assertion_key": "c", "ref": "src/app.py:99"}]
    assert pr.discordance_status([{**_row(), **scored}])["verdict"] == "FAIL"


def test_missing_provider_capacity_prevents_witness_work(isolated):
    artifact = isolated / "d4.md"
    artifact.write_text(_d4(20))

    def no_spend(*args, **kwargs):
        pytest.fail("witness work started without a complete panel")

    assert (
        pr.research_trial(
            artifact,
            clones=isolated,
            advise=lambda *a, **k: _answer(),
            witnesses=lambda: (["codex", "cursor"], None),
            offload_fn=no_spend,
        )["status"]
        == "no_witnesses"
    )


def test_router_skips_a_second_seat_from_the_same_provider(monkeypatch):
    import router

    capacity = {"codex": True, "alias": True, "cursor": True, "claude": False}
    monkeypatch.setattr(router, "load_capacity", lambda: capacity)
    monkeypatch.setitem(router.ROUTE_TABLE, "review", {"agents": [{"agent": a} for a in capacity]})
    monkeypatch.setattr(
        pr,
        "_review_providers",
        lambda: {
            "codex": "openai",
            "alias": "openai",
            "cursor": "cursor",
            "claude": "anthropic",
        },
    )

    def select(task, capacity, *, only):
        return next(({"agent": a} for a in capacity if capacity[a] and a in only), None)

    monkeypatch.setattr(router, "select_agent", select)
    assert pr.pick_witnesses() == (["codex", "cursor"], "alias")
    capacity["alias"] = False
    assert pr.pick_witnesses() == (["codex", "cursor"], None)
    capacity["alias"] = True
    capacity["cursor"] = False
    assert pr.pick_witnesses() == (["codex"], None)


def test_incomplete_research_retries_same_corpus(isolated):
    artifact = isolated / "d4.md"
    artifact.write_text(_d4(20))
    kwargs = {
        "clones": isolated,
        "advise": lambda *a, **k: _answer(),
        "witnesses": lambda: (["codex", "cursor"], "claude"),
        "citation_lines": _tip({"src/app.py": 10}),
    }
    failed = pr.research_trial(
        artifact, **kwargs, offload_fn=lambda *a, **k: {"exit": 1, "error": "retry"}
    )
    assert failed["partitions_complete"] == 0
    assert (
        pr.research_trial(artifact, **kwargs, offload_fn=_stub_offload(set()))["status"] == "scored"
    )
    assert pr.second_reader_trial_status()["counted"] == 1


def test_score_trial_retry_is_idempotent_and_repo_scoped(isolated):
    paths = _sealed_audit(isolated, review_defects={"stranske/R#3"})
    assert pr.score_lead_file(**paths)["status"] == "scored"
    assert (
        pr.score_lead_file(**{**paths, "repository": "STRANSKE/AUDIT"})["status"]
        == "already_recorded"
    )
    assert pr.score_lead_file(**{**paths, "repository": "stranske/other"})["status"] == "scored"
    assert pr.trial_status()["uplift"] == 2  # an audit corpus scores under PRC-5


def test_scoring_command_persists_first_terminal_verdict_under_lock(isolated, monkeypatch):
    import fcntl

    keys = [f"C{i}" for i in range(20)]
    pr.append_trial_row(_audit_unit_row(keys))
    _write_audit_truths("stranske/a", "a1", {k: pr.TRUTH_REAL for k in keys})
    original = pr.write_trial_terminal

    def check_lock(verdict):
        with pr.trial_lock_path().open() as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        original(verdict)

    monkeypatch.setattr(pr, "write_trial_terminal", check_lock)
    assert pr.main(["second-reader-truth"]) == 0
    assert pr.trial_terminal_record()["verdict"] == "PASS"
    assert pr.trial_terminal_record()["trial"] == "PRC-5"
    _write_audit_truths("stranske/a", "a1", {k: pr.TRUTH_NOT_REAL for k in keys})
    assert pr.trial_status()["verdict"] == "PASS"  # a later answer never reopens it


def test_boundary_pool_counts_only_first_28_distinct_discordances(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    rows = []
    ts = 1.0
    for corpus in range(3):
        uplift = [f"x{corpus}-{i}" for i in range(5)]
        lead_only = [f"y{corpus}-{i}" for i in range(10)]
        rows.append(
            {
                "trial": pr.SECOND_READER_TRIAL,
                "ts": ts,
                "status": "scored",
                "corpus_id": f"c{corpus}",
                "partitions_complete": 2,
                "partitions_total": 2,
                "uplift": uplift,
                "lead_only": lead_only,
                "fabricated": [],
            }
        )
        ts += 1.0
    status = pr.discordance_status(rows)
    assert status["discordant_pool"] == 28
    assert status["discordant"] == 28
    assert status["verdict"] == "FAIL"


def test_both_sign_test_curtailments_in_one_batch(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    rows = [
        {
            "trial": pr.SECOND_READER_TRIAL,
            "ts": 1.0,
            "status": "scored",
            "corpus_id": "one",
            "partitions_complete": 2,
            "partitions_total": 2,
            "uplift": [f"b{i}" for i in range(19)],
            "lead_only": [],
            "fabricated": [],
        }
    ]
    assert pr.discordance_status(rows)["verdict"] == "PASS"
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state2"))
    fail_rows = [
        {
            "trial": pr.SECOND_READER_TRIAL,
            "ts": 1.0,
            "status": "scored",
            "corpus_id": "one",
            "partitions_complete": 2,
            "partitions_total": 2,
            "uplift": [f"b{i}" for i in range(5)],
            "lead_only": [f"c{i}" for i in range(24)],
            "fabricated": [],
        }
    ]
    assert pr.discordance_status(fail_rows)["verdict"] == "FAIL"


def test_terminal_verdict_stops_later_rows(isolated, monkeypatch):
    pr.write_trial_terminal("FAIL", trial=pr.SECOND_READER_TRIAL)
    boom = lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not spend"))  # noqa: E731
    big = isolated / "after-term.md"
    big.write_text(_d4(21))
    assert pr.research_trial(big, clones=isolated, advise=boom)["status"] == "trial_decided"
    terminal = pr.trial_terminal_record(trial=pr.SECOND_READER_TRIAL)
    assert terminal["verdict"] == "FAIL"
    pr.append_trial_row(_row(b=19))
    assert pr.second_reader_trial_status()["verdict"] == "FAIL"


def _narrated(offload):
    """cursor's composer-2.5 on 2026-12-13: progress lines, then the object inside a json fence."""

    def wrapped(agent, prompt, **kwargs):
        got = offload(agent, prompt, **kwargs)
        if agent == "cursor" and got.get("exit") == 0:
            got = {
                **got,
                "output": "Reading local evidence for PRs #1 and #2.\n\n\nRunning tests.\n```json\n"
                + got["output"]
                + "\n```",
            }
        return got

    return wrapped


def test_a_narrated_fenced_reader_answer_still_completes_its_partition(isolated):
    # All 8 of cursor's partitions in the first real PRC-1 corpus were `invalid` for this shape.
    art = isolated / "D4-verify-merged-2026-12-13T05.md"
    art.write_text(_d4(20))
    row = pr.research_trial(
        art,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["codex", "cursor"], "claude"),
        citation_lines=_tip({"src/app.py": 10}),
        offload_fn=_narrated(_stub_offload(set())),
    )
    assert row["status"] == "scored"
    assert (row["partitions_complete"], row["partitions_total"]) == (4, 4)
    for bad in ("x" * (pr.DIFF_STRAY_PREFIX_CHARS + 1) + "{}", 'note {"a": 1} trailing', "} {}"):
        with pytest.raises((ValueError, json.JSONDecodeError)):
            pr._parse_reader_object(bad)


def test_a_partition_that_fails_on_the_machine_is_retried_once_and_the_rest_reused(isolated):
    art = isolated / "D4-verify-merged-2026-12-13T06.md"
    art.write_text(_d4(20))
    witness = _stub_offload(set())
    calls: list[str] = []

    def flaky(agent, prompt, **kwargs):
        calls.append(agent)
        if len(calls) == 1:
            raise RuntimeError("database is locked")
        return witness(agent, prompt, **kwargs)

    row = pr.research_trial(
        art,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["codex", "cursor"], "claude"),
        citation_lines=_tip({"src/app.py": 10}),
        offload_fn=flaky,
    )
    assert row["status"] == "scored"
    assert len(calls) == 5  # 4 partitions, then the 1 that failed; the 3 complete ones reused


def test_a_rerun_keeps_the_sealed_corpus_plan_and_its_witnesses(isolated):
    art = isolated / "D4-verify-merged-2026-12-13T07.md"
    art.write_text(_d4(20))
    witness = _stub_offload(set())
    seen: list[str] = []

    def down(agent, prompt, **kwargs):
        seen.append(agent)
        if agent == "cursor":
            return {"exit": 70, "error": "down", "agent": agent}
        return witness(agent, prompt, **kwargs)

    first = pr.research_trial(
        art,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["codex", "cursor"], "claude"),
        citation_lines=_tip({"src/app.py": 10}),
        offload_fn=down,
    )
    assert first["status"] == "incomplete"
    seen.clear()
    # capacity now prefers another pair; the re-run still runs the plan it sealed
    again = pr.research_trial(
        art,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["gemini", "cursor"], "codex"),
        citation_lines=_tip({"src/app.py": 10}),
        offload_fn=witness,
    )
    assert again["status"] == "scored" and sorted(again["agents"]) == ["codex", "cursor"]
    assert again["adjudicator"] == "gemini"


def test_a_codex_event_stream_with_narration_in_its_final_message_parses():
    answer = json.dumps({"partition_id": "p1", "categories": {}})
    stream = "\n".join(
        json.dumps(e)
        for e in (
            {"type": "thread.started"},
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": "Reading the diffs.\n```json\n" + answer + "\n```",
                },
            },
            {"type": "turn.completed"},
        )
    )
    assert pr._parse_reader_object(stream) == {"partition_id": "p1", "categories": {}}


def test_a_changed_corpus_under_the_same_lead_seal_gets_a_fresh_plan(isolated):
    # All rows VERIFIED, so the seal (lead defects) is empty both times while the items differ.
    art = isolated / "D4-verify-merged-2026-12-13T08.md"
    art.write_text(_d4(20))
    witness = _stub_offload(set())

    def down(agent, prompt, **kwargs):
        if agent == "cursor":
            return {"exit": 70, "error": "down", "agent": agent}
        return witness(agent, prompt, **kwargs)

    first = pr.research_trial(
        art,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["codex", "cursor"], "claude"),
        citation_lines=_tip({"src/app.py": 10}),
        offload_fn=down,
    )
    assert first["status"] == "incomplete"
    art.write_text(_d4(20, start=1))  # PR 0 replaced by PR 20, same empty seal
    seen: list[str] = []

    def record(agent, prompt, **kwargs):
        seen.append(prompt)
        return witness(agent, prompt, **kwargs)

    again = pr.research_trial(
        art,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["gemini", "cursor"], "codex"),
        citation_lines=_tip({"src/app.py": 10}),
        offload_fn=record,
    )
    assert again["status"] == "scored" and sorted(again["agents"]) == ["cursor", "gemini"]
    assert any("stranske/R#20" in p for p in seen)


def test_a_collab_admin_issue_in_the_table_is_never_named_as_the_contract():
    table = (
        "| `stranske/R` | [#4](https://github.com/stranske/R/pull/4) | "
        "[#9](https://github.com/stranske/Collab-Admin/issues/9) | **VERIFIED** | x | None |\n"
    )
    (item,) = pr.d4_items(table)
    assert item["issue_url"] == ""
    corpus = pr.d4_corpus([item], "r")
    assert "Collab-Admin" not in json.dumps(corpus)


# ---- PRC-2: one citation coordinate system (owner decision 2026-12-15) --------------------------
# Workflows#5838 in PRC-1's only scored corpus: at its merge commit the script has 233 lines and the
# test file 120. The readers had only pr.diff and cited DIFF line numbers under those repository
# paths (script hunk on diff lines 291-529, cited 387-449; test hunk 781-906, cited 883).
SCRIPT_5838 = "scripts/consumer_sync/issue_4427_sync_core_observation.py"
TEST_5838 = "tests/scripts/test_issue_4427_sync_core_observation.py"
KEY_5838 = "stranske/Workflows#5838"
MANIFEST_5838 = {
    KEY_5838: {"merge_commit": "3f2c27d143" + "0" * 30, "files": {SCRIPT_5838: 233, TEST_5838: 120}}
}


def _confirmed(key, refs):
    return _synthesis([(key, D, "partial", ref) for ref in refs])


@pytest.mark.parametrize(
    "refs",
    [
        [f"{SCRIPT_5838}:387-449", f"{TEST_5838}:883"],  # the two PRC-1 citations, verbatim
        [f"{SCRIPT_5838}:200-449", f"{SCRIPT_5838}:120"],  # a range that runs past the file
        ["other/repo_file.py:3", f"{SCRIPT_5838}:120"],  # a path the PR never staged
    ],
)
def test_5838_a_diff_line_citation_under_a_repo_path_is_never_valid(refs):
    got = pr.score_trial(
        _confirmed(KEY_5838, refs), set(), pr.staged_lines(MANIFEST_5838), {KEY_5838: KEY_5838}
    )
    assert got["fabricated"] and got["uplift"] == []
    assert pr.format_second_reader_status(
        {**pr.second_reader_trial_status([]), "fabricated": 1}
    ).count("fabricated 1")


def test_5838_a_staged_file_citation_passes_and_evidence_file_refs_are_not_repo_paths():
    refs = [f"{SCRIPT_5838}:120-140", f"`{TEST_5838}:88`", f"files/{TEST_5838}:1", "pr.diff:387"]
    got = pr.score_trial(
        _confirmed(KEY_5838, refs), set(), pr.staged_lines(MANIFEST_5838), {KEY_5838: KEY_5838}
    )
    assert got["fabricated"] == [] and got["uplift"] == [KEY_5838]
    # Another item's staged file is not this item's coordinate system.
    other = {**MANIFEST_5838, "stranske/Workflows#1": {"merge_commit": None, "files": {}}}
    got = pr.score_trial(
        _confirmed("stranske/Workflows#1", [f"{SCRIPT_5838}:3"] * 2),
        set(),
        pr.staged_lines(other),
        {"stranske/Workflows#1": "stranske/Workflows#1"},
    )
    assert (
        got["fabricated"]
        == [{"assertion_key": "stranske/Workflows#1", "ref": f"{SCRIPT_5838}:3"}] * 2
    )
    # An item that was never staged is unchecked, never counted either way.
    got = pr.score_trial(
        _confirmed("x#1", [f"{SCRIPT_5838}:3"] * 2), set(), pr.staged_lines({}), {}
    )
    assert (got["fabricated"], got["uplift"], got["tip_read_failures"]) == ([], [], 2)


def test_the_reader_instruction_and_the_checker_share_one_coordinate_system():
    corpus = pr.d4_corpus([_d4_item(KEY_5838)], "prc2-x")
    context = " ".join(corpus["shared_context"])
    assert pr.D4_CITATION_RULE in context and "default branch" not in context.replace(
        "never a line of the default branch", ""
    )
    assert f"{pr.D4_STAGED_DIR}/<path>" in pr.D4_CITATION_RULE
    assert pr.D4_EVIDENCE_FILES == {"pr.diff", "issue.json", "pr.json"}


DIFF_5838 = (
    "diff --git a/scripts/old.py b/scripts/old.py\n"
    "deleted file mode 100644\n"
    "--- a/scripts/old.py\n"
    "+++ /dev/null\n"
    "@@ -1,2 +0,0 @@\n"
    "-x\n"
    "-y\n"
    f"diff --git a/{SCRIPT_5838} b/{SCRIPT_5838}\n"
    "new file mode 100644\n"
    "--- /dev/null\n"
    f"+++ b/{SCRIPT_5838}\n"
    "@@ -0,0 +1,3 @@\n"
    "++++ b/not/a/header.py\n"
    "+b\n"
    "+c\n"
    'diff --git "a/docs/sp ace.md" "b/docs/sp ace.md"\n'
    '--- "a/docs/sp ace.md"\n'
    '+++ "b/docs/sp ace.md"\n'
    "@@ -1 +1 @@\n"
    "-a\n"
    "+b\n"
)


def test_d4_diff_paths_reads_only_file_headers():
    assert pr.d4_diff_paths(DIFF_5838) == [SCRIPT_5838, "docs/sp ace.md"]
    with pytest.raises(ValueError):
        pr.d4_diff_paths("diff --git a/x b/x\n--- a/x\n+++ b/../escape.py\n")


def _staging_gh(contents, *, merge="ab" * 20, closing=()):
    calls = []

    def gh_read(*args):
        calls.append(args)
        if args[:2] == ("pr", "diff"):
            return DIFF_5838
        if args[-1] == "closingIssuesReferences":
            return json.dumps({"closingIssuesReferences": list(closing)})
        if args[-1] == "mergeCommit":
            return json.dumps({"mergeCommit": {"oid": merge} if merge else None})
        if args[-1] == "title,body":
            return json.dumps({"title": "t", "body": "contract"})
        if args[0] == "api":
            url = args[-1]
            assert url.endswith(f"?ref={merge}"), url
            path = url.split("/contents/", 1)[1].split("?", 1)[0]
            return contents[path.replace("%20", " ")]
        raise AssertionError(args)

    return gh_read, calls


def test_staging_writes_the_merge_commit_files_and_their_manifest(isolated, monkeypatch):
    contents = {SCRIPT_5838: "".join(f"l{i}\n" for i in range(233)), "docs/sp ace.md": "b\n"}
    gh_read, calls = _staging_gh(contents)
    monkeypatch.setattr(pr, "_read_d4_github", gh_read)
    evidence = isolated / "evidence"
    evidence.mkdir()
    manifest = pr._stage_d4_evidence([_d4_item(KEY_5838)], evidence)
    item_dir = evidence / KEY_5838
    assert manifest == {
        KEY_5838: {"merge_commit": "ab" * 20, "files": {SCRIPT_5838: 233, "docs/sp ace.md": 1}}
    }
    assert (item_dir / pr.D4_STAGED_DIR / SCRIPT_5838).read_text() == contents[SCRIPT_5838]
    assert not (item_dir / pr.D4_STAGED_DIR / "scripts/old.py").exists()  # deleted: nothing staged
    assert (item_dir / "pr.diff").read_text() == DIFF_5838
    # A merged PR without a merge commit cannot be given coordinates: the corpus is unstaged.
    gh_read, _ = _staging_gh(contents, merge=None)
    monkeypatch.setattr(pr, "_read_d4_github", gh_read)
    with pytest.raises(ValueError, match="no merge commit"):
        pr._stage_d4_evidence([_d4_item(KEY_5838)], isolated / "evidence2")


def test_research_trial_scores_citations_in_the_staged_files_end_to_end(isolated, monkeypatch):
    # Every PR's diff is DIFF_5838; at the merge commit the script has 233 lines. #3 is cited
    # correctly; in a second corpus #4 is cited at a diff line, which is a fabrication.
    contents = {SCRIPT_5838: "".join(f"l{i}\n" for i in range(233)), "docs/sp ace.md": "b\n"}
    gh_read, _ = _staging_gh(contents)
    monkeypatch.setattr(pr, "_read_d4_github", gh_read)
    prompts = []

    def offload(witness, key):
        def run(agent, prompt, **kwargs):
            prompts.append(prompt)
            if "Read the local evidence at" in prompt:
                evidence = Path(re.search(r"Read the local evidence at (.+?) using", prompt)[1])
                staged = evidence / key / pr.D4_STAGED_DIR / SCRIPT_5838
                assert len(staged.read_text().splitlines()) == 233
            return witness(agent, prompt, **kwargs)

        return run

    art = isolated / "D4-verify-merged-2026-12-16T01.md"
    art.write_text(_d4(20))
    row = pr.research_trial(
        art,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["codex", "cursor"], "claude"),
        offload_fn=offload(
            _stub_offload({"stranske/R#3"}, {"stranske/R#3": f"{SCRIPT_5838}:120"}), "stranske/R#3"
        ),
    )
    assert (
        row["status"] == "scored" and row["fabricated"] == [] and row["uplift"] == ["stranske/R#3"]
    )
    assert any(pr.D4_CITATION_RULE in p for p in prompts)
    work = (
        pr.trial_dir() / "trials" / f"{pr.SECOND_READER_TRIAL.lower().replace('-', '')}-{art.stem}"
    )
    assert pr._read_json(work / "staged.json")["stranske/R#3"]["files"][SCRIPT_5838] == 233
    assert "fabricated 0" in pr.format_second_reader_status(pr.second_reader_trial_status())

    art2 = isolated / "D4-verify-merged-2026-12-16T02.md"
    art2.write_text(_d4(20, start=20))
    row = pr.research_trial(
        art2,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["codex", "cursor"], "claude"),
        offload_fn=offload(
            _stub_offload({"stranske/R#24"}, {"stranske/R#24": f"{SCRIPT_5838}:387-449"}),
            "stranske/R#24",
        ),
    )
    assert row["status"] == "scored", json.dumps(
        {k: v for k, v in row.items() if k not in ("item_order", "lead_defects", "corpus_ref")}
    )
    # PRC-3: the review checked its own citations first. Both witnesses were asked to correct their
    # diff-line citation; this stub cannot answer, so #24 is unresolved: never b, never fabricated.
    assert (
        row["fabricated"],
        row["uplift"],
        row["citations_invalid_first_pass"],
        row["citations_corrected"],
        row["citations_unresolved"],
    ) == ([], [], 2, 0, ["stranske/R#24"]), row
    assert any(p.startswith("Citation correction") for p in prompts)
    assert pr.second_reader_trial_status()["verdict"] is None


def test_prc4_is_registered_and_earlier_terminals_never_block_it(isolated):
    assert pr.SECOND_READER_TRIAL == "PRC-4"
    assert (
        pr.SECOND_READER_POOL,
        pr.SECOND_READER_PASS_REAL,
        pr.SECOND_READER_MAX_NOT_REAL,
        pr.SECOND_READER_REDIRECT_UNDETERMINED,
        pr.SECOND_READER_YIELD_PRS,
        pr.TRIAL_STOP,
    ) == (20, 15, 5, 10, 20, "2027-02-28")
    assert pr.trial_terminal_path("PRC-1").name == "corpus-trial-terminal.json"
    assert pr.trial_terminal_path("PRC-3").name == "corpus-trial-terminal-PRC-3.json"
    assert pr.trial_terminal_path("PRC-4").name == "corpus-trial-terminal-PRC-4.json"
    assert pr.trial_terminal_path().name == "corpus-trial-terminal-PRC-5.json"
    earlier = {}
    for trial in ("PRC-1", "PRC-2", "PRC-3"):
        path = pr.trial_terminal_path(trial)
        path.parent.mkdir(parents=True, exist_ok=True)
        earlier[path] = json.dumps({"trial": trial, "ts": 1797193888.5, "verdict": "FAIL"})
        path.write_text(earlier[path])
    with pr.trial_path().open("a") as handle:  # earlier trials' scored rows stay in the record
        handle.write(json.dumps(_row(b=2, fabricated=[{"ref": "x"}]) | {"trial": "PRC-1"}) + "\n")
        handle.write(json.dumps(_row(b=8, c=9, fabricated=[{"ref": "y"}]) | {"trial": "PRC-2"}))
        handle.write("\n")
    status = pr.second_reader_trial_status()
    assert (status["trial"], status["verdict"], status["fabricated"], status["judged"]) == (
        "PRC-4",
        None,
        0,
        0,
    )
    line = pr.format_second_reader_status(status)
    assert line.startswith("PRC-4: review-only findings judged 0 of 20 (real 0, not real 0;")
    assert line.endswith("verdict: pending (stop rule 2027-02-28)")
    late = pr.second_reader_trial_status(today="2027-03-01")
    assert late["never_arrived"] == "condition never arrived: 0 of 20"
    pr.write_trial_terminal("PASS", trial="PRC-4")
    assert pr.trial_terminal_record(trial="PRC-4")["verdict"] == "PASS"
    assert pr.trial_terminal_record() is None  # PRC-4's terminal never blocks PRC-5
    pr.write_trial_terminal("REDIRECT", trial="PRC-4")  # only PASS or FAIL is terminal
    for path, before in earlier.items():
        assert path.read_text() == before  # earlier terminals are never rewritten


def test_the_corpus_and_items_whose_result_is_known_are_excluded(isolated):
    art = isolated / "D4-verify-merged-2026-12-10T02.md"
    art.write_text(_d4(20))

    def never(*a, **k):
        pytest.fail("an excluded corpus must spend nothing")

    got = pr.research_trial(art, clones=isolated, advise=never, witnesses=never, offload_fn=never)
    assert got["status"] == "excluded_known_result" and pr.trial_rows() == []
    known = {
        "trial": pr.SECOND_READER_TRIAL,
        "status": "scored",
        "surface": pr.RESEARCH_REVIEW_SURFACE,
        "corpus_id": "later",
        "uplift": ["stranske/Doc-Lineage#242", "stranske/R#1"],
        "lead_only": ["stranske/Workflows#5838"],
        "fabricated": [],
        "partitions_complete": 2,
        "partitions_total": 2,
    }
    assert pr.trial_discordances([known]) == [("b", "later", "stranske/R#1")]
    # PRC-2's four scored corpora and their items are known results for PRC-3.
    for stem in ("2026-10-20T18", "2026-12-02T01", "2026-12-04T01", "2026-12-06T02"):
        art = isolated / f"D4-verify-merged-{stem}.md"
        art.write_text(_d4(20))
        got = pr.research_trial(
            art, clones=isolated, advise=never, witnesses=never, offload_fn=never
        )
        assert got["status"] == "excluded_known_result"
    known2 = {**known, "uplift": ["stranske/Workflows#5737", "stranske/R#1"], "lead_only": []}
    known2["lead_only"] = ["stranske/Manager-Database#1977"]  # PRC-2 lead-only items too
    assert pr.trial_discordances([known2]) == [("b", "later", "stranske/R#1")]
    assert len(pr._PRC2_SCORED_ITEMS) == 80
    # PRC-3's six scored corpora and their items are known results for PRC-4.
    for stem in ("2026-12-01T01", "2026-11-27T00", "2026-11-17T00", "2026-11-11T23"):
        art = isolated / f"D4-verify-merged-{stem}.md"
        art.write_text(_d4(20))
        got = pr.research_trial(
            art, clones=isolated, advise=never, witnesses=never, offload_fn=never
        )
        assert got["status"] == "excluded_known_result"
    known3 = {**known, "uplift": ["stranske/Ready#679", "stranske/R#1"], "lead_only": []}
    assert pr.trial_discordances([known3]) == [("b", "later", "stranske/R#1")]
    assert len(pr._PRC3_SCORED_ITEMS) == 117


# ---- PRC-3: the review checks its own citations; one evidence standard; muse is no seat ----------
# PRC-2 ended FAIL on one adjudicator citation, "tests/baseline/issue.json" on
# Portable-Alpha-Extension-Model#2408 (D4-verify-merged-2026-10-20T18): the item's evidence file put
# under a repository folder. At its merge commit those files were staged instead:
KEY_2408 = "stranske/Portable-Alpha-Extension-Model#2408"
MANIFEST_2408 = {
    KEY_2408: {
        "merge_commit": "7771a74e" + "0" * 32,
        "files": {
            "tests/baseline/adapter.py": 121,
            "tests/baseline/test_coverage_manifest.py": 142,
        },
    }
}


def _synthesis_2408(adjudicator_refs):
    # The two witnesses disagree on #2408; the adjudicator (cursor) upholds it.
    synthesis = _synthesis(
        [
            (KEY_2408, D, "partial", "tests/baseline/test_coverage_manifest.py:75-88"),
            (KEY_2408, OK, "satisfied", "tests/baseline/adapter.py:58-87"),
        ],
        decisions=[
            {
                "assertion_key": KEY_2408,
                "decision": "uphold_finding",
                "rationale": "r",
                "evidence_refs": list(adjudicator_refs),
            }
        ],
    )
    synthesis["adjudicator"]["provenance"] = {"agent": "cursor"}
    synthesis["partition_provenance"] = [
        {"partition_id": KEY_2408, "agent": "codex"},
    ]
    synthesis["review_id"] = "prc3-t"
    return synthesis


def _corrector(replacement, calls):
    def offload(agent, prompt, **kwargs):
        calls.append((agent, prompt))
        # The D4 wrapper appends the evidence description after the JSON list.
        asked = json.JSONDecoder().raw_decode(prompt.split("Citations:\n", 1)[1])[0]
        out = {
            "corrections": [
                {"assertion_key": a["assertion_key"], "ref": a["ref"], "replacement": replacement}
                for a in asked
            ]
        }
        return {"exit": 0, "output": json.dumps(out), "agent": agent}

    return offload


@pytest.mark.parametrize(
    "replacement, uplift, corrected, unresolved",
    [
        # The author cites the staged evidence file basename, not a repository path under files/.
        ("issue.json", [KEY_2408], 1, []),
        # A guessed line range in an unrelated staged file cannot replace an evidence-file mistake.
        ("tests/baseline/adapter.py:1-10", [], 0, [KEY_2408]),
        # No staged citation for that evidence: the item is unresolved, never confirmed.
        (None, [], 0, [KEY_2408]),
        # A "correction" that is itself invalid (past the end of the staged file) fixes nothing.
        ("tests/baseline/adapter.py:120-200", [], 0, [KEY_2408]),
    ],
)
def test_2408_the_review_returns_an_invalid_citation_to_its_author_once(
    replacement, uplift, corrected, unresolved
):
    synthesis = _synthesis_2408(
        ["tests/baseline/test_coverage_manifest.py:75-88", "tests/baseline/issue.json"]
    )
    lines = pr.staged_lines(MANIFEST_2408)
    groups = {KEY_2408: KEY_2408}
    # Unchecked, PRC-2's scorer counts the issue-file path as fabricated: the FAIL that ended PRC-2.
    assert pr.score_trial(synthesis, set(), lines, groups)["fabricated"] == [
        {"assertion_key": KEY_2408, "ref": "tests/baseline/issue.json"}
    ]
    calls = []
    check = pr.recheck_citations(
        synthesis,
        lines,
        groups,
        manifest=MANIFEST_2408,
        offload_fn=_corrector(replacement, calls),
        timeout=5,
    )
    # One call, to the agent that wrote the citation (the adjudicator), naming its staged files.
    assert [agent for agent, _ in calls] == ["cursor"]
    assert '"tests/baseline/adapter.py": 121' in calls[0][1]
    assert '"adjudicator_rationale": "r"' in calls[0][1]
    assert check == {"invalid_first_pass": 1, "corrected": corrected, "unresolved": unresolved}
    got = pr.score_trial(synthesis, set(), lines, groups)
    assert (got["fabricated"], got["uplift"]) == ([], uplift)


def test_citation_replacement_rejects_non_citations_and_evidence_laundering():
    lines = pr.staged_lines(MANIFEST_2408)
    groups = {KEY_2408: KEY_2408}
    cases = (
        ("tests/baseline/issue.json", ""),
        ("tests/baseline/issue.json", "none"),
        ("tests/baseline/issue.json", "some prose explanation"),
        ("tests/baseline/issue.json", "https://example.com/x.py:1"),
        ("tests/baseline/issue.json", "/tmp/x.py:1"),
        ("tests/baseline/missing.py:10", "issue.json"),
        ("tests/baseline/adapter.py:120-200", "issue.json"),
    )
    outcomes = {}
    for invalid_ref, replacement in cases:
        synthesis = _synthesis_2408(["tests/baseline/test_coverage_manifest.py:75-88", invalid_ref])
        check = pr.recheck_citations(
            synthesis,
            lines,
            groups,
            manifest=MANIFEST_2408,
            offload_fn=_corrector(replacement, []),
            timeout=5,
        )
        outcomes[invalid_ref, replacement] = (
            check,
            pr.score_trial(synthesis, set(), lines, groups)["uplift"],
        )
    unresolved = {"invalid_first_pass": 1, "corrected": 0, "unresolved": [KEY_2408]}
    assert outcomes == dict.fromkeys(cases, (unresolved, []))


def test_correction_prompt_uses_each_witness_finding_for_shared_key():
    invalid_ref = "tests/baseline/adapter.py:122"
    synthesis = _synthesis(
        [(KEY_2408, D, "partial", invalid_ref), (KEY_2408, D, "partial", invalid_ref)]
    )
    first, second = synthesis["categories"][D]
    first.update(partition_id="p0", summary="First witness summary")
    first["evidence"][0]["observation"] = "First witness observation"
    second.update(partition_id="p1", summary="Second witness summary")
    second["evidence"][0]["observation"] = "Second witness observation"
    synthesis["partition_provenance"] = [
        {"partition_id": "p0", "agent": "codex"},
        {"partition_id": "p1", "agent": "cursor"},
    ]
    calls = []
    check = pr.recheck_citations(
        synthesis,
        pr.staged_lines(MANIFEST_2408),
        {KEY_2408: KEY_2408},
        manifest=MANIFEST_2408,
        offload_fn=_corrector("tests/baseline/adapter.py:121", calls),
        timeout=5,
    )
    prompts = {agent: json.loads(prompt.split("Citations:\n", 1)[1]) for agent, prompt in calls}
    common = {
        "assertion_key": KEY_2408,
        "ref": invalid_ref,
        "staged_files": MANIFEST_2408[KEY_2408]["files"],
    }
    assert prompts == {
        "codex": [
            {
                **common,
                "finding_summary": first["summary"],
                "evidence_observation": "First witness observation",
            }
        ],
        "cursor": [
            {
                **common,
                "finding_summary": second["summary"],
                "evidence_observation": "Second witness observation",
            }
        ],
    }
    assert check == {"invalid_first_pass": 2, "corrected": 2, "unresolved": []}


def test_a_failed_correction_call_leaves_the_item_unresolved_and_valid_citations_cost_nothing():
    synthesis = _synthesis_2408(["tests/baseline/issue.json"])

    def broken(agent, prompt, **kwargs):
        raise RuntimeError("provider down")

    lines = pr.staged_lines(MANIFEST_2408)
    check = pr.recheck_citations(
        synthesis, lines, {KEY_2408: KEY_2408}, manifest=MANIFEST_2408, offload_fn=broken, timeout=5
    )
    assert check["unresolved"] == [KEY_2408] and KEY_2408 not in pr.review_confirmed(synthesis)

    def never(*a, **k):
        pytest.fail("valid citations need no correction call")

    clean = _synthesis_2408(["tests/baseline/adapter.py:58-87"])
    check = pr.recheck_citations(
        clean, lines, {KEY_2408: KEY_2408}, manifest=MANIFEST_2408, offload_fn=never, timeout=5
    )
    assert check == {"invalid_first_pass": 0, "corrected": 0, "unresolved": []}
    assert pr.score_trial(clean, set(), lines, {KEY_2408: KEY_2408})["uplift"] == [KEY_2408]


def test_research_trial_takes_the_authors_correction_end_to_end(isolated, monkeypatch):
    contents = {SCRIPT_5838: "".join(f"l{i}\n" for i in range(233)), "docs/sp ace.md": "b\n"}
    gh_read, _ = _staging_gh(contents)
    monkeypatch.setattr(pr, "_read_d4_github", gh_read)
    witness = _stub_offload({"stranske/R#4"}, {"stranske/R#4": f"{SCRIPT_5838}:387-449"})
    asked = []

    def offload(agent, prompt, **kwargs):
        if prompt.startswith("Citation correction"):
            return _corrector(f"{SCRIPT_5838}:120-140", asked)(agent, prompt, **kwargs)
        return witness(agent, prompt, **kwargs)

    art = isolated / "D4-verify-merged-2026-12-16T03.md"
    art.write_text(_d4(20))
    row = pr.research_trial(
        art,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["codex", "cursor"], "claude"),
        offload_fn=offload,
    )
    assert sorted(agent for agent, _ in asked) == ["codex", "cursor"]  # each witness, once
    assert (
        row["status"],
        row["fabricated"],
        row["uplift"],
        row["citations_invalid_first_pass"],
        row["citations_corrected"],
        row["citations_unresolved"],
    ) == ("scored", [], ["stranske/R#4"], 2, 2, [])
    # The corrected citation is what the synthesis on disk carries.
    work = (
        pr.trial_dir() / "trials" / f"{pr.SECOND_READER_TRIAL.lower().replace('-', '')}-{art.stem}"
    )
    assert f"{SCRIPT_5838}:120-140" in (work / "synthesis.json").read_text()
    assert pr._read_json(work / "synthesis.json")["citation_check"]["corrected"] == 2


def test_readers_and_adjudicator_get_the_leads_evidence_standard_and_the_prs_own_body(
    isolated, monkeypatch
):
    corpus = pr.d4_corpus([_d4_item(KEY_5838)], "prc3-x")
    assert pr.D4_EVIDENCE_STANDARD in corpus["shared_context"]
    assert "deliberate-break" in pr.D4_EVIDENCE_STANDARD and "is a claim" in pr.D4_EVIDENCE_STANDARD
    # Staging writes the PR's own body even when an issue is the contract.
    contents = {SCRIPT_5838: "x\n", "docs/sp ace.md": "b\n"}
    gh_read, _ = _staging_gh(contents, closing=[{"url": "https://github.com/stranske/R/issues/9"}])
    monkeypatch.setattr(pr, "_read_d4_github", gh_read)
    evidence = isolated / "evidence"
    evidence.mkdir()
    pr._stage_d4_evidence([_d4_item("stranske/R#5")], evidence)
    assert (evidence / "stranske/R#5" / "pr.json").exists()
    assert (evidence / "stranske/R#5" / "issue.json").exists()
    # Every role's prompt (readers and the adjudicator) carries both rules.
    prompts = []
    witness = _stub_offload({"stranske/R#4"})

    def offload(agent, prompt, **kwargs):
        prompts.append(prompt)
        return witness(agent, prompt, **kwargs)

    art = isolated / "D4-verify-merged-2026-12-16T04.md"
    art.write_text(_d4(20))
    pr.research_trial(
        art,
        clones=isolated,
        advise=lambda *a, **k: _answer(),
        witnesses=lambda: (["codex", "cursor"], "claude"),
        offload_fn=offload,
    )
    assert prompts and all(
        pr.D4_EVIDENCE_STANDARD in p and pr.D4_CITATION_RULE in p for p in prompts
    )


def test_muse_is_never_a_seat_of_the_corpus_review(monkeypatch):
    import router

    capacity = {"muse": True, "codex": True, "cursor": True, "gemini": True}
    monkeypatch.setattr(router, "load_capacity", lambda: capacity)
    monkeypatch.setitem(router.ROUTE_TABLE, "review", {"agents": [{"agent": a} for a in capacity]})
    monkeypatch.setattr(
        pr,
        "_review_providers",
        lambda: {"muse": "mistral", "codex": "openai", "cursor": "cursor", "gemini": "google"},
    )

    def select(task, capacity, *, only):
        return next(({"agent": a} for a in capacity if capacity[a] and a in only), None)

    monkeypatch.setattr(router, "select_agent", select)
    assert pr.pick_witnesses() == (["codex", "cursor"], "gemini")
    assert "muse" in pr.TRIAL_EXCLUDED_BACKENDS


# ---- PRC-4: the review as a SECOND reader; its review-only findings judged by truth no reader wrote --


def _prc3_row(keys, corpus_id, synthesis=None):
    return {**_d4_unit_row(keys, corpus_id=corpus_id), "trial": "PRC-3", "synthesis": synthesis}


def test_the_population_is_prc3s_first_sample_then_prc4s_own_findings(isolated):
    first = list(pr.SECOND_READER_FIRST_SAMPLE)
    assert len(first) == 15 and len({pr._canonical_d4_key(k) for k in first}) == 15
    rows = [
        _prc3_row(first[:7] + ["stranske/Counter_Risk#1295"], "p3a"),  # a known PRC-2 result
        _prc3_row(list(reversed(first[7:])), "p3b"),
        {**_d4_unit_row(["stranske/R#2", "STRANSKE/ready#679", "stranske/R#1"]), "trial": "PRC-4"},
        {**_d4_unit_row(["stranske/R#2"], corpus_id="again"), "trial": "PRC-4"},
        {**_d4_unit_row(["o/a#1"]), "trial": "PRC-4", "surface": "repo-audit:phase-3"},
    ]
    pop = pr.second_reader_population(rows)
    units = [u["unit"] for u in pop["units"]]
    # The first sample in its pre-registered order, wherever PRC-3 recorded it; then PRC-4's findings
    # in plan order, a known result (Ready#679, PRC-3's) and a repeated PR skipped, no audit assertion.
    assert units == [pr._canonical_d4_key(k) for k in first] + ["stranske/r#2", "stranske/r#1"]
    assert [(c["trial"], c["corpus_id"]) for c in pop["corpora"]] == [
        ("PRC-3", "p3a"),
        ("PRC-3", "p3b"),
        ("PRC-4", "d4"),
        ("PRC-4", "again"),
    ]


def test_a_break_component_is_read_where_the_review_states_the_defect():
    def syn(evidence, action=None):
        finding = {
            **_finding("k", D, "remaining"),
            "evidence": evidence,
            "recommended_action": action,
        }
        return {"categories": {D: [finding, dict(finding)]}, "adjudication": {"conflicts": []}}

    absent = {
        "type": "absence_gate",
        "ref": "pr.json",
        "observation": "no deliberate-break run shown",
    }
    satisfied = {"type": "test", "ref": "t.py:1", "observation": "Deliberate-break gate rejects x"}
    assert "deliberate-break" in pr.unit_break_component(syn([absent]), "k")
    assert pr.unit_break_component(syn([satisfied]), "k") == ""  # satisfied evidence never counts
    assert pr.unit_break_component(syn([], "Record break -> revert output"), "k")
    assert pr.unit_break_component(syn([], "Run the 14-day orphan search"), "k") == ""


def test_finding_hollow_counts_only_what_the_finding_claims():
    """1078/2035 (2026-12-19): the issue named the break test, the check ran its whole file, and the
    hollow nodes were older tests the PR never touched; the named test discriminated."""
    named = "test_same_fund_name_under_two_firms_stays_distinct"
    row = {
        "verdict": "PASS",
        "node_verdict": "FAIL_HOLLOW_NODES",
        "tests_from": "issue",
        "hollow_nodes": ["tests/t.py::test_normalize_entity_name[x]"],
    }
    assert pr.finding_hollow(row, f"Named test: tests/t.py::{named}") is False
    assert pr.finding_hollow(row, None) is None  # the issue text was needed and unread
    assert pr.finding_hollow({**row, "hollow_nodes": [f"tests/t.py::{named}"]}, named) is True
    assert pr.finding_hollow({**row, "verdict": "FAIL_HOLLOW"}, "") is True
    assert pr.finding_hollow({**row, "tests_from": "pr"}, "") is True  # the PR's own tests
    assert pr.finding_hollow({"verdict": "PASS", "tests_from": "issue"}, "") is False
    assert pr.finding_hollow(None, "") is None
    # Break demo (2026-12-19): with finding_hollow returning is_hollow alone, the first case reads
    # True, and the first sample read REAL 4 / NOT_REAL 4 instead of REAL 2 / NOT_REAL 6.


@pytest.mark.parametrize(
    "closed, repair, component, verdict, hollow, expected",
    [
        (False, True, False, None, None, "PENDING"),  # one clock: never final before the window
        (True, True, False, None, None, "REAL"),
        (True, False, True, "PASS", True, "REAL"),
        (True, False, True, None, None, "PENDING"),  # the check has not run yet
        (True, None, False, None, None, "UNDETERMINED"),
        (True, "unstated_reference", False, None, None, "UNDETERMINED"),
        (True, False, True, "UNRUNNABLE", None, "UNDETERMINED"),
        (True, False, True, "PASS", None, "UNDETERMINED"),
        (True, False, True, "PASS", False, "NOT_REAL"),
        (True, False, False, None, None, "NOT_REAL"),
    ],
)
def test_unit_truth_is_the_pre_registered_table(
    closed, repair, component, verdict, hollow, expected
):
    got = pr.unit_truth(
        window_closed=closed,
        repair=repair,
        break_component=component,
        break_verdict=verdict,
        break_hollow=hollow,
    )
    assert got == expected


def _walk(truths, items=20):
    keys = [f"stranske/R#{i}" for i in range(len(truths))]
    pop = pr.second_reader_population(
        [{**_d4_unit_row(keys, items=items), "trial": pr.SECOND_READER_TRIAL}]
    )
    return pr.second_reader_status(
        pop, {pr._canonical_d4_key(k): {"truth": t} for k, t in zip(keys, truths) if t}
    )


def test_the_walk_decides_on_its_first_event():
    R, N, U = pr.TRUTH_REAL, pr.TRUTH_NOT_REAL, pr.TRUTH_UNDETERMINED
    empty = _walk([])
    assert (empty["verdict"], empty["judged"], empty["reviewed_prs"]) == (None, 0, 0)
    # A unit not yet final is skipped, never counted either way.
    got = _walk([None, R, N, N, N, N, N])
    assert (got["verdict"], got["pending"], got["not_real"]) == (None, 1, 5)
    got = _walk([R, N, N, N, N, N, N])
    assert (got["verdict"], got["verdict_reason"], got["judged"]) == ("FAIL", "precision", 7)
    got = _walk([U] * 9 + [R])
    assert got["verdict"] is None and got["undetermined"] == 9
    assert _walk([U] * 10)["verdict"] == "REDIRECT"
    got = _walk([R] * 15 + [N] * 5)
    assert (got["verdict"], got["real"], got["reviewed_prs"]) == ("PASS", 15, 20)
    assert _walk([R] * 14 + [N] * 5 + [R])["verdict"] == "PASS"
    # 15 real in 400 PRs reviewed is under one per 20: the yield fails a precise review.
    assert _walk([R] * 15 + [N] * 5, items=400)["verdict_reason"] == "yield"


def test_the_truth_pass_decides_what_is_due_and_redecides_an_earlier_rule(isolated):
    keys = ["stranske/R#1", "stranske/R#2", "stranske/R#3"]
    syn = isolated / "synthesis.json"
    finding = {
        **_finding("stranske/R#2", D, "remaining"),
        "evidence": [
            {"type": "absence_gate", "ref": "pr.json", "observation": "no deliberate break"}
        ],
    }
    syn.write_text(json.dumps({"categories": {D: [finding, dict(finding)]}}))
    pr.append_trial_row({**_d4_unit_row(keys), "synthesis": str(syn)})
    now = 1_800_000_000
    window = 30 * 86400
    merged = {
        "stranske/R#1": now - window - 5,
        "stranske/R#2": now - window - 5,
        "stranske/R#3": now,
    }
    calls = []

    def facts(key):
        return {
            "repo": "stranske/R",
            "number": int(key.rsplit("#", 1)[1]),
            "merged_ts": merged[key],
            "merge_sha": "m",
            "head": "h",
            "closing_issues": [],
        }

    def repair(f, **kw):
        calls.append(("repair", f["number"]))
        return (f["number"] == 1, "stub")

    def brk(key, head):
        calls.append(("break", key))
        return {"verdict": "PASS", "tests_from": "pr"}

    stubs = {"facts_fn": facts, "repair_fn": repair, "break_fn": brk, "issue_fn": lambda k: ""}
    assert pr.second_reader_truth(now=now, **stubs)["decided_now"] == 3
    got = {u: t["truth"] for u, t in pr.second_reader_truths().items()}
    assert got == {"stranske/r#1": "REAL", "stranske/r#2": "NOT_REAL", "stranske/r#3": "PENDING"}
    assert ("repair", 3) not in calls  # an open window spends no repair search
    calls.clear()
    assert pr.second_reader_truth(now=now, **stubs)["decided_now"] == 0
    assert (
        calls == [("break", "stranske/R#3")] or calls == []
    )  # only the pending unit is read again
    # A row decided under an earlier rule is decided again.
    path = pr.second_reader_truth_path()
    path.write_text(
        path.read_text()
        + json.dumps({"trial": pr.SECOND_READER_TRIAL, "unit": "stranske/r#2", "truth": "REAL"})
        + "\n"
    )
    assert pr.second_reader_truths()["stranske/r#2"]["truth"] == "REAL"
    pr.second_reader_truth(now=now, **stubs)
    assert pr.second_reader_truths()["stranske/r#2"]["truth"] == "NOT_REAL"
    pr.write_trial_terminal("FAIL")  # PRC-5's terminal never stops PRC-4's truth pass
    assert pr.second_reader_truth(now=now, **stubs)["status"] == "ran"
    pr.write_trial_terminal("FAIL", trial=pr.SECOND_READER_TRIAL)
    assert pr.second_reader_truth(now=now, **stubs) == {"status": "trial_decided"}


@pytest.mark.parametrize(
    "truth_label, count, expected_verdict",
    [
        (pr.TRUTH_NOT_REAL, 6, "FAIL"),
        (pr.TRUTH_UNDETERMINED, 10, "REDIRECT"),
    ],
)
def test_prc3_first_sample_verdict_halts_research_trial_without_terminal(
    isolated, truth_label, count, expected_verdict
):
    first = list(pr.SECOND_READER_FIRST_SAMPLE)
    pr.trial_path().parent.mkdir(parents=True, exist_ok=True)
    with pr.trial_path().open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_prc3_row(first, "prc3-live")) + "\n")
    _write_truths(dict.fromkeys(first[:count], truth_label))
    assert not pr.trial_terminal_path(trial=pr.SECOND_READER_TRIAL).exists()

    d4 = pr.second_reader_trial_status()
    assert d4["verdict"] == expected_verdict

    def never(*a, **k):
        pytest.fail("already-decided trial must not spend or dispatch")

    art = isolated / "D4-verify-merged-2026-12-19T01.md"
    art.write_text(_d4(20))
    got = pr.research_trial(art, clones=isolated, advise=never, witnesses=never, offload_fn=never)
    assert got["status"] == "trial_decided"
    assert got["verdict"] == expected_verdict
    assert pr.trial_rows(trial=pr.SECOND_READER_TRIAL) == []
    assert not pr.trial_terminal_path(trial=pr.SECOND_READER_TRIAL).exists()


@pytest.mark.parametrize("command", ["research-trial", "score-trial"])
@pytest.mark.parametrize(
    "repair_value, count, expected_verdict, expect_terminal",
    [
        (False, 6, "FAIL", "FAIL"),
        (None, 10, "REDIRECT", None),
    ],
)
def test_main_runs_second_reader_truth_before_research_trial_and_score_trial(
    isolated, monkeypatch, capsys, command, repair_value, count, expected_verdict, expect_terminal
):
    first = list(pr.SECOND_READER_FIRST_SAMPLE[:count])
    pr.trial_path().parent.mkdir(parents=True, exist_ok=True)
    with pr.trial_path().open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_prc3_row(first, "prc3-live")) + "\n")
    assert not pr.second_reader_truth_path().exists()
    assert not pr.trial_terminal_path(trial=pr.SECOND_READER_TRIAL).exists()

    old_merge = 1_000_000_000

    def fake_facts(key):
        repo, _, number = key.rpartition("#")
        return {
            "repo": repo,
            "number": int(number),
            "merged_ts": old_merge,
            "merge_sha": "a" * 40,
            "head": "b" * 40,
            "closing_issues": [],
        }

    def fake_repair(f, **kw):
        return (repair_value, "stub")

    def never(*a, **k):
        pytest.fail("already-decided trial must not spend or dispatch")

    monkeypatch.setattr(ca, "advise", never)
    monkeypatch.setattr(pr, "_unit_facts", fake_facts)
    monkeypatch.setattr(pr, "_unit_repair", fake_repair)
    monkeypatch.setattr(pr, "_unit_break", never)
    monkeypatch.setattr(pr, "_stage_d4_evidence", never)

    if command == "research-trial":
        art = isolated / "D4-verify-merged-2026-12-19T02.md"
        art.write_text(_d4(20))
        rc = pr.main(
            [command, "--d4-artifact", str(art), "--clones", str(isolated)],
            offload_fn=never,
        )
    else:
        paths = _sealed_audit(isolated, review_defects={"stranske/R#3"})
        score_lead_file = pr.score_lead_file

        def score_after_truth(**kwargs):
            assert pr.second_reader_truth_path().exists()
            terminal = pr.trial_terminal_record(trial=pr.SECOND_READER_TRIAL)
            assert (terminal or {}).get("verdict") == expect_terminal
            return score_lead_file(**kwargs)

        monkeypatch.setattr(pr, "score_lead_file", score_after_truth)
        rc = pr.main(
            [
                command,
                "--synthesis",
                str(paths["synthesis_path"]),
                "--plan",
                str(paths["plan_path"]),
                "--repository",
                paths["repository"],
                "--lead",
                str(paths["lead_path"]),
                "--repo-root",
                str(paths["repo_root"]),
                "--surface",
                paths["surface"],
                "--corpus-ref",
                paths["corpus_ref"],
            ]
        )
    assert rc == 0
    out_lines = capsys.readouterr().out.strip().splitlines()
    payload = json.loads(out_lines[0])
    if command == "research-trial":
        assert payload["status"] == "trial_decided"
        assert payload["verdict"] == expected_verdict
    else:
        assert payload["status"] == "scored"
    assert payload["second_reader_truth"]["decided_now"] == count
    term = pr.trial_terminal_record(trial=pr.SECOND_READER_TRIAL)
    assert (term or {}).get("verdict") == expect_terminal
    assert pr.trial_rows(trial=pr.SECOND_READER_TRIAL) == []


@pytest.mark.parametrize(
    "post_pass, expected",
    [
        ({"status": "ran", "decided_now": 3}, {"status": "ran", "decided_now": 5}),
        (
            {"status": "no_due_units", "decided_now": 7},
            {"status": "no_due_units", "decided_now": 7},
        ),
    ],
    ids=["both_ran_sums_decided_now", "post_pass_not_ran_replaces"],
)
def test_main_research_trial_merges_post_scoring_second_reader_truth(
    isolated, monkeypatch, capsys, post_pass, expected
):
    passes = [{"status": "ran", "decided_now": 2}, post_pass]
    calls = []

    def fake_truth(*a, **k):
        calls.append(1)
        return dict(passes[len(calls) - 1])

    monkeypatch.setattr(pr, "second_reader_truth", fake_truth)
    monkeypatch.setattr(pr, "research_trial", lambda *a, **k: {"status": "scored", "uplift": 1})
    art = isolated / "D4-verify-merged-2026-12-19T05.md"
    art.write_text(_d4(20))

    rc = pr.main(["research-trial", "--d4-artifact", str(art), "--clones", str(isolated)])

    assert rc == 0
    assert len(calls) == 2  # pre-pass, then post-pass after the scored uplift
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[0])
    assert payload["status"] == "scored"
    assert payload["second_reader_truth"] == expected


def test_custom_trial_file_reads_prc3_verdict_and_scopes_already_recorded_to_current_trial(
    isolated,
):
    first = list(pr.SECOND_READER_FIRST_SAMPLE)
    custom = isolated / "custom-trials.jsonl"
    custom.write_text(json.dumps(_prc3_row(first, "prc3-custom")) + "\n", encoding="utf-8")
    _write_truths(dict.fromkeys(first[:6], pr.TRUTH_NOT_REAL))
    assert not pr.trial_terminal_path(trial=pr.SECOND_READER_TRIAL).exists()

    def never(*a, **k):
        pytest.fail("already-decided trial must not spend or dispatch")

    art = isolated / "D4-verify-merged-2026-12-19T03.md"
    art.write_text(_d4(20))
    got = pr.research_trial(
        art, clones=isolated, trial_file=custom, advise=never, witnesses=never, offload_fn=never
    )
    assert got["status"] == "trial_decided" and got["verdict"] == "FAIL"

    _write_truths(dict.fromkeys(first[:6], pr.TRUTH_REAL))  # now pending, not decided
    art2 = isolated / "D4-verify-merged-2026-12-19T04.md"
    art2.write_text(_d4(20))
    review_id = f"{pr.SECOND_READER_TRIAL.lower().replace('-', '')}-{art2.stem}"[:96]
    research_corpus_id = pr.corpus_identity(pr.d4_corpus(pr.d4_items(art2.read_text()), review_id))
    counted_row = {
        "status": "scored",
        "surface": pr.RESEARCH_REVIEW_SURFACE,
        "corpus_id": research_corpus_id,
        "partitions_complete": 2,
        "partitions_total": 2,
    }
    with custom.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({**counted_row, "trial": "PRC-3"}) + "\n")
    got = pr.research_trial(
        art2,
        clones=isolated,
        trial_file=custom,
        advise=lambda *a, **k: {"offered": False, "capabilities": []},
        witnesses=never,
        offload_fn=never,
    )
    assert got["status"] == "not_offered"

    with custom.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({**counted_row, "trial": pr.SECOND_READER_TRIAL}) + "\n")
    got = pr.research_trial(
        art2, clones=isolated, trial_file=custom, advise=never, witnesses=never, offload_fn=never
    )
    assert got["status"] == "already_recorded"


# ---- PRC-5: repo-audit phase-3 lists -------------------------------------------------------------


def _audit_unit_row(keys, *, items=20, corpus_id="a1", repository="stranske/a", ref="/r/a.md"):
    """A counted PRC-5 audit corpus whose review-only findings are `keys`."""
    return {
        "trial": pr.TRIAL_ID,
        "status": "scored",
        "surface": pr.AUDIT_TRIAL_SURFACE,
        "corpus_ref": ref,
        "corpus_id": corpus_id,
        "repository": repository,
        "items": items,
        "uplift": list(keys),
        "lead_only": [],
        "item_order": list(keys),
        "fabricated": [],
        "partitions_complete": 2,
        "partitions_total": 2,
    }


def _write_audit_truths(repository, corpus_id, truths):
    path = pr.audit_truth_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        for key, truth in truths.items():
            unit = f"{repository}|{corpus_id}|{key}"
            handle.write(json.dumps({"trial": pr.TRIAL_ID, "unit": unit, "truth": truth}) + "\n")


def _candidates(n, kept=(), **over):
    return {
        "repository": "stranske/Ready",
        "tip": "a" * 40,
        "candidates": [
            {"key": f"C{i}", "claim": f"defect {i}", "citations": [f"src/m.py:{i + 1}"]}
            for i in range(n)
        ],
        "defects": list(kept),
        **over,
    }


def test_prc5_is_registered_on_the_audit_surface_with_prc4s_bar():
    assert (pr.TRIAL_ID, pr.SECOND_READER_TRIAL) == ("PRC-5", "PRC-4")
    assert (pr.AUDIT_TRIAL_SURFACE, pr.AUDIT_TRIAL_REGISTERED, pr.AUDIT_TRIAL_STOP) == (
        "repo-audit:phase-3",
        "2026-12-19",
        "2027-03-31",
    )
    # The arrival rows are never reviews that ran, on the monitor's side too (one population).
    import value_chain_monitor as monitor

    assert pr.AUDIT_ARRIVAL_STATUSES <= monitor.CORPUS_NOT_OFFERED_STATUSES
    assert pr.audit_truth_path() != pr.second_reader_truth_path()


def test_audit_arrival_records_every_round_and_seals_a_qualifying_list(isolated, monkeypatch):
    """BREAK DEMO: dropping the candidate-file digest from the arrival row, or recording a list of
    fewer than 20 as awaiting review, fails this test; each reverted by string."""
    monkeypatch.setattr(pr, "AUDIT_TRIAL_STOP", "9999-12-31")
    art = isolated / "artifacts"
    art.mkdir()
    rounds = {
        "none.md": ("Scorecard: 3 work\n", None),
        "small.md": ("Scorecard: 3 work\n`Phase 3 candidates: 7`\n", None),
        "nofile.md": ("Scorecard: 3 work\n- **Phase 3 candidates:** 24\n", None),
        "bad.md": ("Phase 3 candidates: 22\n", _candidates(19)),
        "good.md": ("Scorecard: 9 work\nPhase 3 candidates: 23\n", _candidates(23, ["C2", "C5"])),
    }
    for name, (text, cands) in rounds.items():
        (art / name).write_text(text)
        if cands is not None:
            pr.audit_candidate_file(art / name).write_text(json.dumps(cands))
    got = {name: pr.audit_arrival(art / name)["status"] for name in rounds}
    assert got == {
        "none.md": "unstated_count",
        "small.md": "too_small",
        "nofile.md": "no_candidate_file",
        "bad.md": "invalid_candidate_file",
        "good.md": "awaiting_review",
    }
    assert pr.audit_arrival(art / "good.md")["status"] == "already_recorded"
    sealed = next(r for r in pr.trial_rows() if r["status"] == "awaiting_review")
    raw = pr.audit_candidate_file(art / "good.md").read_bytes()
    assert sealed["candidate_sha256"] == hashlib.sha256(raw).hexdigest()
    assert sealed["lead_seal_sha256"] == pr.lead_seal_digest({"C2", "C5"})
    assert (sealed["items"], sealed["tip"], sealed["repository"]) == (
        23,
        "a" * 40,
        "stranske/ready",
    )

    status = pr.trial_status()
    assert (status["rounds_seen"], status["qualifying_seen"], status["awaiting_review"]) == (
        5,
        3,
        1,
    )
    assert (status["no_candidate_file"], status["under_minimum"], status["unstated_count"]) == (
        2,
        1,
        1,
    )
    assert status["verdict"] is None
    line = pr.format_trial_status(status)
    assert line.startswith("PRC-5 (repo-audit phase-3 lists of >= 20 candidates, pre-registered")
    assert "awaiting review 1, no candidate file 2" in line and "verdict: pending" in line


def test_audit_arrival_command_runs_under_the_trial_lock(isolated, monkeypatch):
    monkeypatch.setattr(pr, "AUDIT_TRIAL_STOP", "9999-12-31")
    out = isolated / "round.md"
    out.write_text("Phase 3 candidates: 3\n")
    assert pr.main(["audit-arrival", "--out", str(out)]) == 0
    assert [r["status"] for r in pr.trial_rows()] == ["too_small"]


def test_prc5_walks_audit_units_with_prc4s_bar(isolated):
    keys = [f"C{i}" for i in range(8)]
    pr.append_trial_row(_audit_unit_row(keys, items=40))
    _write_audit_truths("stranske/a", "a1", {k: pr.TRUTH_NOT_REAL for k in keys[:6]})
    status = pr.trial_status()
    assert (status["judged"], status["not_real"], status["verdict"]) == (6, 6, "FAIL")
    assert status["verdict_reason"] == "precision"
    # A D4 row in the record is not part of PRC-5.
    assert (
        pr.audit_population([_d4_unit_row(["stranske/R#1"]) | {"trial": pr.TRIAL_ID}])["units"]
        == []
    )


@pytest.mark.parametrize(
    ("rows", "truths", "verdict"),
    [
        ([], {}, ("RETIRE", "no qualifying list by the stop date")),
        ("arrived", {}, ("FAIL", "short pool, 0 of 0")),
        ("units", {f"C{i}": "REAL" for i in range(5)}, ("PASS", "short pool, 5 of 5")),
        ("units", {f"C{i}": "REAL" for i in range(4)}, ("FAIL", "short pool, 4 of 4")),
    ],
)
def test_the_stop_date_decides_a_missing_or_short_pool(isolated, rows, truths, verdict):
    """2027-03-31: no qualifying list is RETIRE (the owner's rule); a short pool is decided by the exact
    one-sided test at its n (5 of 5: p .031 passes; 4 of 4: p .0625 fails)."""
    if rows == "arrived":
        pr.append_trial_row(
            {
                "surface": pr.AUDIT_TRIAL_SURFACE,
                "corpus_ref": "/r/x.md",
                "status": "awaiting_review",
                "items": 21,
            }
        )
    elif rows == "units":
        pr.append_trial_row(_audit_unit_row([f"C{i}" for i in range(5)], items=20))
        _write_audit_truths("stranske/a", "a1", truths)
    before = pr.trial_status(today="2027-03-31")
    assert before["verdict"] is None
    after = pr.trial_status(today="2027-04-01")
    assert (after["verdict"], after["verdict_reason"]) == verdict


def test_exact_one_sided_tail():
    assert pr.exact_one_sided_p(15, 20) == pytest.approx(0.0207, abs=1e-4)
    assert pr.exact_one_sided_p(5, 5) == pytest.approx(0.03125)
    assert pr.exact_one_sided_p(0, 0) == 1.0


def test_stop_date_short_pool_yield_counts_corpora_without_findings(isolated, monkeypatch):
    monkeypatch.setattr(pr, "AUDIT_TRIAL_STOP", "2000-01-01")
    keys = [f"C{i}" for i in range(5)]
    pr.append_trial_row(_audit_unit_row(keys, items=20))
    _write_audit_truths("stranske/a", "a1", dict.fromkeys(keys, pr.TRUTH_REAL))
    for i in range(4):
        pr.append_trial_row(_audit_unit_row([], items=25, corpus_id=f"empty{i}", ref=f"/r/{i}.md"))

    assert pr.main(["second-reader-truth"]) == 0
    status = pr.trial_status()
    assert (status["real"], status["judged"], status["reviewed_prs"], status["verdict"]) == (
        5,
        5,
        120,
        "FAIL",
    )
    assert pr.trial_terminal_record()["verdict"] == "FAIL"


def test_post_stop_arrival_latches_retire_without_queuing_review(isolated, monkeypatch):
    monkeypatch.setattr(pr, "AUDIT_TRIAL_STOP", "2000-01-01")
    out = isolated / "late.md"
    out.write_text("Phase 3 candidates: 20\n")
    pr.audit_candidate_file(out).write_text(json.dumps(_candidates(20)))

    assert pr.trial_status()["verdict"] == "RETIRE"
    assert pr.main(["audit-arrival", "--out", str(out)]) == 0
    status = pr.trial_status()
    assert (status["verdict"], status["awaiting_review"]) == ("RETIRE", 0)
    terminal = pr.trial_terminal_record()
    assert terminal["verdict"] == "RETIRE"

    # The recorded verdict must block arrivals even when the cutoff check does not.
    monkeypatch.setattr(pr, "AUDIT_TRIAL_STOP", "9999-12-31")
    assert pr.main(["audit-arrival", "--out", str(out)]) == 0
    assert pr.trial_rows() == []
    assert pr.trial_terminal_record() == terminal
