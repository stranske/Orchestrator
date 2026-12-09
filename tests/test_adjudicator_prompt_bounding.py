"""A qualified adjudication case fits its prompt bound by dropping COPIES, then derivable bytes.

And the live grading's scaffold rule: a merge that changed only a bootstrap marker is FAIL truth
for the adjudicator's shadow grade, whatever the durability sweep labelled it.
"""

import hashlib
import json
import os
import subprocess

import pytest

import adjudicator_live as live
import adjudicator_retro as retro
import roles

CRITERIA = [f"Criterion {n} holds." for n in range(1, 5)]
BODY = "## Acceptance Criteria\n" + "".join(f"- {text}\n" for text in CRITERIA)


@pytest.fixture
def bounded(tmp_path):
    """A merge modifying one large file and adding one note; every criterion maps to every path,
    exactly as `adjudicator_live.certify` maps them."""
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {key: value for key, value in os.environ.items() if key not in retro._GIT_LOCATION_VARS}

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], env=env, text=True)

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    big = "".join(f"line_{n:05d} = {n}\n" for n in range(2000))
    (repo / "big.py").write_text(big)
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD").strip()
    (repo / "big.py").write_text(big.replace("line_00007 = 7\n", "line_00007 = 70\n"))
    (repo / "notes.md").write_text("Evidence note.\n")
    git("add", ".")
    git("commit", "-qm", "evaluated")
    sha = git("rev-parse", "HEAD").strip()
    patch = git("diff", base, sha)
    paths = ["big.py", "notes.md"]

    def make(*, truncated=False, paths=paths):
        row = {
            "case_id": "bounded",
            "target": "owner/repo#7",
            "packet": {
                "target": "owner/repo#7",
                "disputed_finding": {"body": "Blocker text.", "decision": {"evaluated_sha": sha}},
                "ground_truth_evidence": {
                    "head_sha": sha,
                    "merge_sha": sha,
                    "diff_summary": [{"path": path} for path in paths],
                    "diff_patch": {
                        "revision": sha,
                        "text": patch,
                        **({"truncated": True} if truncated else {}),
                    },
                    "gate_runs": ["gate-run"],
                },
            },
            "collection_requirements": {
                "source_paths": list(paths),
                "acceptance": [
                    {"criterion": text, "location": f"git-path:{path}"}
                    for text in CRITERIA
                    for path in paths
                ],
            },
            "inventory_provenance": {
                "source_criterion_tasks": BODY,
                "pr_body_sha256": hashlib.sha256(BODY.encode()).hexdigest(),
            },
        }
        qualification = {
            "comparison_base": base,
            "snapshot": {"number": 7, "headRefOid": sha, "body": BODY},
            "criterion_mapping": [
                {
                    "criterion": text,
                    "evidence_locations": [f"git-path:{path}" for path in paths],
                    "unknowns": [],
                }
                for text in CRITERIA
            ],
        }
        return row, qualification

    return repo, git, make, len(big.encode())


def _snapshot(case):
    return roles._collected_snapshot(case)


def _prompt_bytes(packet):
    prompt = roles.ROLE_REGISTRY["adjudicator"].build_prompt(
        {"case": packet, "complete_collected_case": True}
    )
    return len(prompt.encode("utf-8"))


def test_acceptance_copies_become_references_and_the_case_fits(bounded):
    repo, _git, make, big_bytes = bounded
    row, qualification = make()
    packet = _snapshot(retro.qualify_collected_case(row, repo, qualification))
    collection = packet["ground_truth_evidence"]["collected_evidence"]
    artifacts = collection["acceptance_artifacts"]
    assert len(artifacts) == 8
    assert all("bytes_utf8" not in item for item in artifacts)
    assert {item["bytes_ref"] for item in artifacts} == {"source:big.py", "source:notes.md"}
    # The sources and the before-source still carry their complete bytes: nothing was over the bound.
    assert all("bytes_utf8" in record for record in collection["sources"])
    assert "bytes_utf8" in collection["before_sources"][0]
    bounding = packet["ground_truth_evidence"]["qualification"]["prompt_bounding"]
    assert bounding == {
        "acceptance_bytes_deduplicated": 8,
        "before_bytes_omitted": [],
        "source_bytes_omitted": [],
        "diff_patch_complete": True,
    }
    # The four copies of big.py the old inventory carried would not fit a bound this deduplicated
    # case meets: this is the 2026-12-07 `prompt_too_large` shape (Workflows#3769).
    limit = _prompt_bytes(packet) + 64
    assert _prompt_bytes(packet) + 4 * big_bytes > limit
    row, qualification = make()
    assert retro.qualify_collected_case(row, repo, qualification, prompt_byte_limit=limit)


def test_before_bytes_then_largest_source_drop_only_when_still_over_the_bound(bounded):
    repo, _git, make, big_bytes = bounded
    row, qualification = make()
    fits = _prompt_bytes(_snapshot(retro.qualify_collected_case(row, repo, qualification)))
    # Just under the deduplicated size: dropping the before-source (derivable) is enough.
    row, qualification = make()
    packet = _snapshot(
        retro.qualify_collected_case(row, repo, qualification, prompt_byte_limit=fits - 1)
    )
    collection = packet["ground_truth_evidence"]["collected_evidence"]
    bounding = packet["ground_truth_evidence"]["qualification"]["prompt_bounding"]
    assert bounding["before_bytes_omitted"] == ["big.py"]
    assert bounding["source_bytes_omitted"] == []
    before = collection["before_sources"][0]
    assert "bytes_utf8" not in before and before["bytes_omitted"] == retro.OMITTED_PROMPT_BOUND
    assert len(before["sha256"]) == 64  # still bound to its exact blob
    # Far under: the largest after-source goes next, the small one stays.
    row, qualification = make()
    packet = _snapshot(
        retro.qualify_collected_case(
            row, repo, qualification, prompt_byte_limit=fits - 2 * big_bytes + 4096
        )
    )
    bounding = packet["ground_truth_evidence"]["qualification"]["prompt_bounding"]
    assert bounding["source_bytes_omitted"] == ["big.py"]
    sources = {
        r["path"]: r for r in packet["ground_truth_evidence"]["collected_evidence"]["sources"]
    }
    assert "bytes_utf8" not in sources["big.py"] and "bytes_utf8" in sources["notes.md"]
    assert _prompt_bytes(packet) <= fits - 2 * big_bytes + 4096


def test_a_truncated_patch_never_buys_an_omission(bounded):
    repo, _git, make, _big = bounded
    row, qualification = make()
    fits = _prompt_bytes(_snapshot(retro.qualify_collected_case(row, repo, qualification)))
    row, qualification = make(truncated=True)
    with pytest.raises(ValueError, match="prompt exceeds"):
        retro.qualify_collected_case(row, repo, qualification, prompt_byte_limit=fits - 1)


def test_unreadable_blobs_are_identified_without_bytes_only_when_asked(bounded):
    repo, git, make, _big = bounded
    (repo / "notes.md").write_bytes(b"caf\xe9 latin-1 note\n")
    git("add", ".")
    git("commit", "-q", "--amend", "--no-edit")
    sha = git("rev-parse", "HEAD").strip()
    row, _qualification = make()
    row["packet"]["disputed_finding"]["decision"]["evaluated_sha"] = sha
    strict = retro.collect_case_evidence(row, repository=repo)
    assert {"kind": "unsupported_source_encoding", "path": "notes.md"} in strict["gaps"]
    assert strict["complete"] is False
    lenient = retro.collect_case_evidence(row, repository=repo, omit_unreadable=True)
    assert lenient["complete"] is True, lenient["gaps"]
    note = next(r for r in lenient["sources"] if r["path"] == "notes.md")
    assert note["bytes_omitted"] == retro.OMITTED_NOT_UTF8 and "bytes_utf8" not in note
    assert note["sha256"] == hashlib.sha256(b"caf\xe9 latin-1 note\n").hexdigest()
    small = retro.collect_case_evidence(row, repository=repo, byte_limit=64, omit_unreadable=True)
    big = next(r for r in small["sources"] if r["path"] == "big.py")
    assert big["bytes_omitted"] == retro.OMITTED_OVER_LIMIT and big["complete"] is True
    assert small["complete"] is True


def test_the_role_prompt_explains_references_and_omissions(bounded):
    repo, _git, make, _big = bounded
    row, qualification = make()
    prompt = roles.ROLE_REGISTRY["adjudicator"].build_prompt(
        {
            "case": _snapshot(retro.qualify_collected_case(row, repo, qualification)),
            "complete_collected_case": True,
        }
    )
    assert "bytes_ref means the same bytes as the named source record" in prompt
    assert "bytes_omitted" in prompt


BOOT = "<!-- bootstrap for codex on issue #12 run:44002003775-1 -->\n"


def _row(paths, texts=None, truth="PASS", decision="uphold_blocker", diff=None):
    sources = [{"path": p, "bytes_utf8": t} for p, t in (texts or {}).items()]
    return {
        "certification": {"status": "certified", "paths": paths},
        "decision": decision,
        "later_truth": truth,
        "packet": {
            "ground_truth_evidence": {
                "collected_evidence": {"sources": sources},
                **({"diff_summary": diff} if diff is not None else {}),
            }
        },
    }


@pytest.mark.parametrize(
    "row,expected",
    [
        (_row(["agents/codex-12.md"], {"agents/codex-12.md": BOOT}), True),
        (
            _row(
                ["agents/codex-12.md", "agents/claude-12.md"],
                {"agents/codex-12.md": BOOT, "agents/claude-12.md": BOOT},
            ),
            True,
        ),
        # One marker's bytes are absent: unknown is not relabelled.
        (_row(["agents/codex-12.md", "agents/claude-12.md"], {"agents/codex-12.md": BOOT}), False),
        (_row(["agents/codex-12.md"], {"agents/codex-12.md": BOOT + "real notes\n"}), False),
        (_row(["agents/codex-12.md", "src/x.py"], {"agents/codex-12.md": BOOT}), False),
        (_row(["agents/codex-12.md"], diff=[{"path": "agents/codex-12.md", "additions": 1}]), True),
        (_row(["agents/codex-12.md"], diff=[{"path": "agents/codex-12.md", "additions": 9}]), None),
        (_row([]), None),
    ],
)
def test_scaffold_only_merge_reads_paths_and_bytes(row, expected):
    assert live.scaffold_only_merge(row) is expected


def test_refresh_truth_relabels_scaffold_merges_for_the_shadow_grade_only(monkeypatch):
    refreshed = []

    def durability(rows, db=None):
        refreshed.append(db)
        for row in rows:
            if row.get("decision"):
                row["later_truth"] = row.get("durability_label", row.get("later_truth"))

    monkeypatch.setattr(live.retro, "_refresh_saved_verdicts", durability)
    scaffold = _row(["agents/codex-12.md"], {"agents/codex-12.md": BOOT})
    scaffold["durability_label"] = "PASS"
    real = _row(["src/x.py"], {"src/x.py": "x = 1\n"}, decision="reject_blocker")
    unknown = _row([])
    broke = _row(["agents/codex-12.md"], {"agents/codex-12.md": BOOT}, truth="FAIL")
    rows = [scaffold, real, unknown, broke]
    for _ in range(2):  # idempotent: durability resets the label each refresh, the rule re-applies
        live.refresh_truth(rows)
        assert scaffold["later_truth"] == "FAIL"
        assert scaffold["truth_basis"] == live.SCAFFOLD_TRUTH_BASIS
        assert scaffold["durability_truth"] == "PASS"
        assert real["later_truth"] == "PASS" and "truth_basis" not in real
        assert unknown["later_truth"] == "PASS" and "truth_basis" not in unknown
        assert broke["later_truth"] == "FAIL" and "truth_basis" not in broke
    summary = live.live_summary(rows)
    assert summary["graded"] == 4
    assert summary["graded_truth_fail"] == 2 and summary["graded_truth_scaffold"] == 1
    assert summary["agree_truth_fail"] == 2  # both upheld blockers were right
    assert summary["agree_truth_pass"] == 1  # the reject on a real durable merge
    assert refreshed == [None, None]


def test_every_reader_uses_the_one_truth_refresh():
    """renewal_conditions and the live report read truth through `refresh_truth`, never around it."""
    import inspect

    import renewal_conditions

    needle = "refresh_" + "truth(rows"
    assert inspect.getsource(renewal_conditions.adjudicator_live_pool).count(needle) == 1
    source = inspect.getsource(live)
    assert source.count("retro._refresh_saved_" + "verdicts(rows") == 1  # inside refresh_truth only
    assert json.dumps(live.SCAFFOLD_TRUTH_BASIS) == '"scaffold_only_merge"'


GOOD = {
    "decision": "reject_blocker",
    "confidence": "high",
    "rationale": "The supplied diff contradicts the blocker.",
    "evidence_assessment": [
        {
            "claim": "test missing",
            "status": "contradicted",
            "evidence_ref": "diff",
            "reason": "The diff adds the test.",
        }
    ],
    "ground_truth_refs": ["diff"],
    "recommended_next_step": "Inspect the added test.",
    "evidence_gaps": [],
}
CASE = {
    "target": "owner/repo#9",
    "source": "live",
    "disputed_finding": {"body": "Blocker: test missing."},
    "ground_truth_evidence": {"diff": "+def test_x(): ..."},
}


@pytest.fixture
def backends(monkeypatch):
    """Scripted backends: name -> output; records the order asked and the `only` sets routed."""
    script: dict[str, dict] = {}
    asked: list[str] = []
    routed: list = []

    def offload(backend, prompt, **kwargs):
        asked.append(backend)
        return {"run_id": f"offload:{backend}:{len(asked)}", **script[backend]}

    def route_role(name, cap=None, *, only=None, **kwargs):
        routed.append(only)
        order = [b for b in ("gemini", "cursor", "codex") if only is None or b in only]
        return {"agent": order[0]} if order else None

    monkeypatch.setattr(roles.dispatcher, "offload", offload)
    monkeypatch.setattr(roles, "route_role", route_role)
    monkeypatch.setattr(roles.feedback, "record_role_run", lambda **kwargs: None)
    monkeypatch.setattr(roles, "_role_capability_event", lambda *a, **k: None)
    return script, asked, routed


def test_a_contract_or_transport_failure_asks_the_next_eligible_backend(backends):
    script, asked, routed = backends
    script["gemini"] = {"exit": 0, "output": json.dumps({"adjudication": "reject"})}
    script["cursor"] = {"exit": 7, "error": "agent exited 7", "output": ""}
    script["codex"] = {"exit": 0, "output": json.dumps(GOOD)}
    result = roles.run_adjudicator_agent(case=CASE, dispatch=True)
    assert asked == ["gemini", "cursor", "codex"]
    assert routed[1] == set(roles.ROLE_REGISTRY["adjudicator"].eligible_backends) - {"gemini"}
    assert result["backend"] == "codex" and result["errors"] == []
    assert result["proposal"]["decision"] == "reject_blocker"
    assert [a["backend"] for a in result["fallback_attempts"]] == ["gemini", "cursor"]
    assert "unexpected top-level keys" in result["fallback_attempts"][0]["errors"][0]


def test_a_pinned_backend_keeps_one_attempt(backends):
    script, asked, _routed = backends
    script["gemini"] = {"exit": 0, "output": json.dumps({"adjudication": "reject"})}
    result = roles.run_adjudicator_agent(case=CASE, dispatch=True, backend="gemini")
    assert asked == ["gemini"] and result["proposal"] is None
    assert any("unexpected top-level keys" in e for e in result["errors"])


def test_fallback_stops_at_the_attempt_cap(backends, monkeypatch):
    script, asked, _routed = backends
    monkeypatch.setattr(roles, "ADJUDICATOR_MAX_BACKEND_ATTEMPTS", 2)
    for name in ("gemini", "cursor", "codex"):
        script[name] = {"exit": 70, "error": "agent returned no stdout", "output": ""}
    result = roles.run_adjudicator_agent(case=CASE, dispatch=True)
    assert asked == ["gemini", "cursor"] and result["proposal"] is None
    assert result["decision_source"] == "baseline_needs_more_evidence"
    assert any("exit=70" in e for e in result["errors"])
