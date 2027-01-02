"""A qualified adjudication case fits its prompt bound by dropping COPIES, then derivable bytes.

And the live grading's scaffold rule: a merge that changed only a bootstrap marker is FAIL truth
for the adjudicator's shadow grade, whatever the durability sweep labelled it.
"""

import hashlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

import adjudicator_live as live
import adjudicator_retro as retro
import roles


@pytest.fixture(autouse=True)
def _durability_truth_label(monkeypatch):
    """These tests pin the durability label's grading; the acceptance-primary label (default
    since 2026-12-10) is pinned in tests/test_adjudicator_acceptance_truth.py."""
    monkeypatch.setenv("ORCH_ADJUDICATOR_TRUTH", "durability")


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


def test_a_truncated_patch_never_buys_a_source_omission(bounded):
    """With the patch clipped the sources are the only complete copy: none may be dropped.

    The clipped excerpt itself is the derivable partial copy, so it goes first (attempt 4,
    2026-12-10: all 4 "prompt exceeds" refusals of attempt 3 were clipped patches); when the
    case still does not fit, it is refused, never shortened.
    """
    repo, _git, make, _big = bounded
    row, qualification = make()
    fits = _prompt_bytes(_snapshot(retro.qualify_collected_case(row, repo, qualification)))
    row, qualification = make(truncated=True)
    packet = _snapshot(
        retro.qualify_collected_case(row, repo, qualification, prompt_byte_limit=fits - 1)
    )
    bounding = packet["ground_truth_evidence"]["qualification"]["prompt_bounding"]
    assert bounding["clipped_patch_omitted"] is True
    assert bounding["source_bytes_omitted"] == [] and bounding["before_bytes_omitted"] == []
    assert "text" not in packet["ground_truth_evidence"]["diff_patch"]
    row, qualification = make(truncated=True)
    with pytest.raises(ValueError, match="prompt exceeds"):
        retro.qualify_collected_case(row, repo, qualification, prompt_byte_limit=fits // 4)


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
    assert "omitted bytes without such a substitute are missing semantic content" in prompt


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


def test_a_held_or_refused_backend_does_not_spend_an_attempt(backends, monkeypatch):
    # Attempt 5 (2026-12-10): a capacity hold and a refused prompt transport start no process; counted
    # as attempts they used up the cap before codex, the one family that could answer, was asked.
    script, asked, _routed = backends
    monkeypatch.setattr(roles, "ADJUDICATOR_MAX_BACKEND_ATTEMPTS", 1)
    script["gemini"] = {
        "exit": 2,
        "refused": "capacity_shed",
        "error": "gemini is held",
        "output": "",
    }
    script["cursor"] = {"exit": 2, "process_started": False, "prompt_transport_refused": True}
    script["codex"] = {"exit": 0, "output": json.dumps(GOOD)}
    result = roles.run_adjudicator_agent(case=CASE, dispatch=True)
    assert asked == ["gemini", "cursor", "codex"]
    assert result["backend"] == "codex" and result["errors"] == []


def test_each_failed_backend_says_whether_the_machine_or_the_answer_failed(backends):
    # adjudicator_live spends no case attempt on a run whose every backend failed for the
    # machine's reason; that needs each failed attempt to say which kind it was.
    script, asked, _routed = backends
    script["gemini"] = {"exit": 2, "refused": "capacity_shed", "error": "held", "output": ""}
    script["cursor"] = {"exit": 0, "output": "not json"}
    script["codex"] = {
        "exit": 1,
        "output": "You've hit your usage limit.",
        "rate_incident_evidence": {"is_authoritative": True},
    }
    result = roles.run_adjudicator_agent(case=CASE, dispatch=True)
    kinds = {a["backend"]: a["environment"] for a in result["fallback_attempts"]}
    assert kinds == {"gemini": True, "cursor": False, "codex": True}, kinds
    script["cursor"] = {"exit": 2, "process_started": False, "prompt_transport_refused": True}
    asked.clear()
    result = roles.run_adjudicator_agent(case=CASE, dispatch=True)
    assert all(a["environment"] for a in result["fallback_attempts"]), result["fallback_attempts"]


def _pre_bounding_packet(packet: dict) -> dict:
    """Reconstruct the exact pre-#1651 packet shape (acceptance bytes inline, no prompt_bounding)."""
    legacy = json.loads(json.dumps(packet))
    ground = legacy["ground_truth_evidence"]
    collection = ground["collected_evidence"]
    sources = {r["path"]: r for r in collection["sources"]}
    for artifact in collection["acceptance_artifacts"]:
        ref = artifact.pop("bytes_ref", None)
        if isinstance(ref, str) and ref.startswith("source:"):
            artifact["bytes_utf8"] = sources[ref.removeprefix("source:")]["bytes_utf8"]
    qualification = ground["qualification"]
    qualification.pop("prompt_bounding", None)
    qualification.pop("material_evidence_revision", None)
    revision_input = json.loads(json.dumps(legacy))
    revision_collection = revision_input["ground_truth_evidence"]["collected_evidence"]
    revision_collection.pop("repository", None)
    revision_collection["requirements"]["source_paths"].sort()
    revision_collection["sources"].sort(key=lambda record: record["path"])
    revision_input["ground_truth_evidence"]["diff_summary"].sort(key=lambda item: item["path"])
    qualification["material_evidence_revision"] = hashlib.sha256(
        json.dumps(revision_input, sort_keys=True, ensure_ascii=True).encode()
    ).hexdigest()
    return legacy


def _legacy_raw_revision(packet: dict) -> str:
    """Exact pre-#1651 _native_substantive_revision hash (verbatim collection, no normalization)."""
    ground = packet["ground_truth_evidence"]
    material = {
        "target": packet.get("target"),
        "finding": packet.get("disputed_finding"),
        "collection": json.loads(json.dumps(ground["collected_evidence"])),
        "diff": sorted(
            ground.get("diff_summary", []), key=lambda item: json.dumps(item, sort_keys=True)
        ),
        "criteria": sorted(
            [
                {
                    "criterion": mapping.get("criterion"),
                    "evidence_refs": sorted(mapping.get("evidence_locations", [])),
                    "unknown_refs": sorted(
                        item["evidence_ref"]
                        for item in mapping.get("unknowns", [])
                        if isinstance(item, dict) and isinstance(item.get("evidence_ref"), str)
                    ),
                }
                for mapping in ground["criterion_mapping"]
                if isinstance(mapping, dict)
            ],
            key=lambda item: json.dumps(item, sort_keys=True),
        ),
    }
    material["collection"].pop("repository", None)
    for index, replay in enumerate(material["collection"].get("execution_replays", [])):
        if isinstance(replay, dict):
            material["collection"]["execution_replays"][index] = {
                "material_evidence": replay.get("material_evidence"),
                "material_digest": replay.get("material_digest"),
                "historical_execution": "UNKNOWN; fresh replay does not establish native-attempt history",
            }
    requirements = material["collection"].get("requirements")
    if isinstance(requirements, dict) and isinstance(requirements.get("source_paths"), list):
        requirements["source_paths"].sort()
    for key in ("sources", "before_sources", "supporting_sources", "acceptance_artifacts"):
        if isinstance(material["collection"].get(key), list):
            material["collection"][key].sort(key=lambda item: json.dumps(item, sort_keys=True))
    return hashlib.sha256(
        json.dumps(material, sort_keys=True, ensure_ascii=True).encode()
    ).hexdigest()


def _bounded_proposal(decision: str = "reject_blocker") -> dict:
    return {
        "decision": decision,
        "confidence": "high",
        "rationale": "The collected source bytes contradict the disputed blocker.",
        "evidence_assessment": [
            {
                "claim": "Blocker text.",
                "status": "contradicted" if decision == "reject_blocker" else "unverified",
                "evidence_ref": "git-path:big.py",
                "reason": "Inspected big.py at the evaluated commit.",
            }
        ],
        "ground_truth_refs": ["git-path:big.py"],
        "recommended_next_step": "Record the native verification result.",
        "evidence_gaps": [] if decision != "needs_more_evidence" else ["Need runtime check."],
    }


def _seed_legacy_receipt(
    journal: retro.NativeAttemptJournal,
    original: Path,
    legacy_packet: dict,
    *,
    backend_id: str,
    proposal_body: dict | None,
    errors: list[str] | None = None,
) -> tuple[str, str]:
    case_id = legacy_packet["ground_truth_evidence"]["qualification"]["case_id"]
    legacy_revision = _legacy_raw_revision(legacy_packet)
    legacy_digest = hashlib.sha256(
        json.dumps(legacy_packet, sort_keys=True, ensure_ascii=True).encode()
    ).hexdigest()
    report_hash = hashlib.sha256(original.read_bytes()).hexdigest()
    raw = json.dumps(proposal_body if proposal_body is not None else {"bad": True})
    reservation = journal.reserve(case_id, legacy_revision, legacy_digest, report_hash)
    assert reservation["reserved"] is True
    journal.persist_raw(reservation["attempt_id"], {"run_id": backend_id, "output": raw})
    journal.validate(
        reservation["attempt_id"],
        {
            "role": "adjudicator",
            "backend": "gemini",
            "backend_run_id": backend_id,
            "raw_output": raw,
            "proposal": proposal_body,
            "errors": list(errors or []),
            "case": legacy_packet,
        },
    )
    return reservation["attempt_id"], legacy_revision


def test_pre_bounding_paid_receipt_verifies_across_refresh_cohort_and_publish(
    bounded, tmp_path, monkeypatch
):
    repo, _git, make, big_bytes = bounded
    row, qualification = make()
    row.update(run_id="orig-1", decision="needs_more_evidence")
    original = tmp_path / "original.json"
    original.write_text(json.dumps({"rows": [row], "summary": {"graded": 0}, "population": 1}))
    canonical = tmp_path / "canonical.json"
    canonical.write_bytes(original.read_bytes())

    fresh_default = retro.qualify_collected_case(row, repo, qualification)
    fits = _prompt_bytes(_snapshot(fresh_default))
    fresh_tight = retro.qualify_collected_case(
        row, repo, qualification, prompt_byte_limit=fits - 2 * big_bytes + 4096
    )
    legacy_packet = _pre_bounding_packet(_snapshot(fresh_default))

    journal = retro.NativeAttemptJournal(tmp_path / "native.sqlite")
    _seed_legacy_receipt(
        journal,
        original,
        legacy_packet,
        backend_id="legacy-paid-1",
        proposal_body=_bounded_proposal("reject_blocker"),
    )

    monkeypatch.setattr(
        retro.feedback,
        "role_cost_report",
        lambda *_a, **_k: {"status": "unmeasured", "cost_usd": None},
    )
    source_hash = hashlib.sha256(original.read_bytes()).hexdigest()

    for label, case in (("default", fresh_default), ("tight", fresh_tight)):
        refreshed = retro.refresh_native_projection(
            original_report=original,
            output=tmp_path / f"refreshed-{label}.json",
            case_id="bounded",
            case=case,
            journal=journal,
            truth_reader=lambda *_a: "PASS",
        )
        assert refreshed["native_summary"] == {"graded": 1, "agree": 1, "unknown": 0}

        cohort = retro.refresh_native_cohort(
            original_report=original,
            output=tmp_path / f"cohort-{label}.json",
            cases={"bounded": case},
            journal=journal,
            expected_source_hash=source_hash,
            truth_reader=lambda *_a: "PASS",
        )
        assert cohort["native_summary"]["graded"] == 1
        assert cohort["native_summary"]["agree"] == 1

    published = retro.publish_native_cohort(
        original_report=original,
        canonical_path=canonical,
        cases={"bounded": fresh_default},
        journal=journal,
        expected_source_hash=source_hash,
        expected_canonical_hash=hashlib.sha256(canonical.read_bytes()).hexdigest(),
        truth_reader=lambda *_a: "PASS",
        lock_path=tmp_path / ".orchestrator-mirror.publish.lock",
    )
    assert published["summary"]["graded"] == 1
    assert published["native_publication"]["paid_backend_ids"] == ["legacy-paid-1"]


@pytest.mark.parametrize("prior_outcome", ["abstained", "failed"])
def test_pre_bounding_abstained_or_failed_attempt_blocks_duplicate_dispatch(
    bounded, tmp_path, monkeypatch, prior_outcome
):
    repo, _git, make, _big = bounded
    row, qualification = make()
    row.update(run_id="orig-1", decision="needs_more_evidence")
    original = tmp_path / "original.json"
    original.write_text(json.dumps({"rows": [row]}))

    fresh = retro.qualify_collected_case(row, repo, qualification)
    legacy_packet = _pre_bounding_packet(_snapshot(fresh))
    journal = retro.NativeAttemptJournal(tmp_path / "native.sqlite")
    if prior_outcome == "abstained":
        proposal_body, errors = _bounded_proposal("needs_more_evidence"), []
    else:
        proposal_body, errors = None, ["malformed json output"]
    _seed_legacy_receipt(
        journal,
        original,
        legacy_packet,
        backend_id="legacy-nonbinary-1",
        proposal_body=proposal_body,
        errors=errors,
    )

    monkeypatch.setattr(
        roles.dispatcher, "offload", lambda *_a, **_kw: pytest.fail("duplicate paid LLM dispatch")
    )
    with pytest.raises(ValueError, match="already reserved"):
        retro.admit_collected_retry(
            original_report=original,
            output=tmp_path / "retry.json",
            case_id="bounded",
            case=fresh,
            journal=journal,
            backend="gemini",
            dispatch=True,
            cwd=str(repo),
        )


@pytest.mark.parametrize("direction", ["tighten", "loosen"])
def test_changing_packet_byte_limit_does_not_bypass_spend_guard_or_break_refresh(
    bounded, tmp_path, monkeypatch, direction
):
    repo, _git, make, big_bytes = bounded
    row, qualification = make()
    row.update(run_id="orig-1", decision="needs_more_evidence")
    original = tmp_path / "original.json"
    original.write_text(json.dumps({"rows": [row]}))

    case_full = retro.qualify_collected_case(row, repo, qualification)
    fits = _prompt_bytes(_snapshot(case_full))
    case_no_before = retro.qualify_collected_case(
        row, repo, qualification, prompt_byte_limit=fits - 1
    )
    case_no_big = retro.qualify_collected_case(
        row, repo, qualification, prompt_byte_limit=fits - 2 * big_bytes + 4096
    )

    # The patch rebuilds big.py's base bytes from its head bytes, so leaving out only the base side
    # loses nothing. With both sides left out the patch's hunk cannot restore the unchanged lines.
    full_revision = retro._native_substantive_revision(case_full)
    assert retro._native_substantive_revision(case_no_before) == full_revision
    assert retro._native_substantive_revision(case_no_big) != full_revision

    # Part A: after an unresolved attempt, another limit may be paid for only when it restores bytes.
    calls: list[str] = []

    def offload_abstain(*_args, **kwargs):
        calls.append("offload")
        response = {
            "exit": 0,
            "run_id": f"paid-abstain-{len(calls)}",
            "output": json.dumps(_bounded_proposal("needs_more_evidence")),
        }
        kwargs["attempt_started_callback"]({"run_id": response["run_id"]})
        kwargs["attempt_receipt_callback"](response)
        return {**response, "attempt_receipt_callback_called": True}

    monkeypatch.setattr(roles.dispatcher, "offload", offload_abstain)
    monkeypatch.setattr(roles.feedback, "record_role_run", lambda **_kw: None)

    journal_abstain = retro.NativeAttemptJournal(tmp_path / f"abstain-{direction}.sqlite")
    ordered = (
        [case_full, case_no_before, case_no_big]
        if direction == "tighten"
        else [case_no_big, case_no_before, case_full]
    )
    retro.admit_collected_retry(
        original_report=original,
        output=tmp_path / f"first-{direction}.json",
        case_id="bounded",
        case=ordered[0],
        journal=journal_abstain,
        backend="gemini",
        dispatch=True,
        cwd=str(repo),
    )
    assert calls == ["offload"]
    repeats = ordered[1:]
    if direction == "loosen":
        retro.admit_collected_retry(
            original_report=original,
            output=tmp_path / "restored-loosen.json",
            case_id="bounded",
            case=case_no_before,
            journal=journal_abstain,
            backend="gemini",
            dispatch=True,
            cwd=str(repo),
        )
        assert calls == ["offload", "offload"]
        repeats = [case_no_big, case_full]
    paid = list(calls)
    for idx, other_case in enumerate(repeats, start=1):
        with pytest.raises(ValueError, match="already reserved"):
            retro.admit_collected_retry(
                original_report=original,
                output=tmp_path / f"dup-{direction}-{idx}.json",
                case_id="bounded",
                case=other_case,
                journal=journal_abstain,
                backend="gemini",
                dispatch=True,
                cwd=str(repo),
            )
    assert calls == paid

    # Part B: A paid binary receipt admitted at one limit must verify on refresh at another limit.
    def offload_binary(*_args, **kwargs):
        response = {
            "exit": 0,
            "run_id": f"paid-binary-{direction}",
            "output": json.dumps(_bounded_proposal("reject_blocker")),
        }
        kwargs["attempt_started_callback"]({"run_id": response["run_id"]})
        kwargs["attempt_receipt_callback"](response)
        return {**response, "attempt_receipt_callback_called": True}

    monkeypatch.setattr(roles.dispatcher, "offload", offload_binary)
    journal_binary = retro.NativeAttemptJournal(tmp_path / f"binary-{direction}.sqlite")
    retro.admit_collected_retry(
        original_report=original,
        output=tmp_path / f"admit-bin-{direction}.json",
        case_id="bounded",
        case=ordered[0],
        journal=journal_binary,
        backend="gemini",
        dispatch=True,
        cwd=str(repo),
    )
    refreshed = retro.refresh_native_projection(
        original_report=original,
        output=tmp_path / f"refresh-bin-{direction}.json",
        case_id="bounded",
        case=ordered[-1],
        journal=journal_binary,
        truth_reader=lambda *_a: "PASS",
    )
    assert refreshed["native_summary"] == {"graded": 1, "agree": 1, "unknown": 0}


def test_legacy_receipt_matching_stays_fail_closed_on_tampered_or_different_evidence(
    bounded, tmp_path
):
    repo, _git, make, _big = bounded
    row, qualification = make()
    row.update(run_id="orig-1", decision="needs_more_evidence")
    original = tmp_path / "original.json"
    original.write_text(json.dumps({"rows": [row]}))

    fresh = retro.qualify_collected_case(row, repo, qualification)
    legacy_packet = _pre_bounding_packet(_snapshot(fresh))
    journal = retro.NativeAttemptJournal(tmp_path / "native.sqlite")
    attempt_id, _legacy_rev = _seed_legacy_receipt(
        journal,
        original,
        legacy_packet,
        backend_id="legacy-paid-tamper",
        proposal_body=_bounded_proposal("reject_blocker"),
    )

    # A different substantive evidence scope (adding an explicit UNKNOWN ref) must not match.
    changed_qual = json.loads(json.dumps(qualification))
    changed_qual["criterion_mapping"][0]["unknowns"] = [
        {"evidence_ref": "unknown:runtime-log", "owner": "op", "next_action": "collect log"}
    ]
    different_evidence = retro.qualify_collected_case(row, repo, changed_qual)
    assert retro._native_substantive_revision(different_evidence) != (
        retro._native_substantive_revision(fresh)
    )
    with pytest.raises(ValueError, match="trusted native admission"):
        retro.refresh_native_projection(
            original_report=original,
            output=tmp_path / "wrong-evidence.json",
            case_id="bounded",
            case=different_evidence,
            journal=journal,
            truth_reader=lambda *_a: "PASS",
        )

    # A changed task contract (criterion_provenance) must still be rejected on a legacy receipt.
    changed_body = BODY + "\n<!-- extra provenance note -->\n"
    changed_row = json.loads(json.dumps(row))
    changed_row["inventory_provenance"] = {
        "source_criterion_tasks": changed_body,
        "pr_body_sha256": hashlib.sha256(changed_body.encode()).hexdigest(),
    }
    changed_contract = json.loads(json.dumps(qualification))
    changed_contract["snapshot"]["body"] = changed_body
    different_contract = retro.qualify_collected_case(changed_row, repo, changed_contract)
    assert retro._native_substantive_revision(different_contract) == (
        retro._native_substantive_revision(fresh)
    )
    with pytest.raises(ValueError, match="complete task contract"):
        retro.refresh_native_projection(
            original_report=original,
            output=tmp_path / "wrong-contract.json",
            case_id="bounded",
            case=different_contract,
            journal=journal,
            truth_reader=lambda *_a: "PASS",
        )

    # Tampering with validated_json['case'] so it no longer matches case_digest must fail closed.
    tampered_journal = retro.NativeAttemptJournal(tmp_path / "tampered.sqlite")
    tampered_id, _ = _seed_legacy_receipt(
        tampered_journal,
        original,
        legacy_packet,
        backend_id="legacy-paid-tampered-case",
        proposal_body=_bounded_proposal("reject_blocker"),
    )
    with sqlite3.connect(tampered_journal.path) as conn:
        raw_val = json.loads(
            conn.execute(
                "SELECT validated_json FROM native_attempts WHERE attempt_id=?", (tampered_id,)
            ).fetchone()[0]
        )
        raw_val["case"]["metadata_only"] = True
        conn.execute(
            "UPDATE native_attempts SET validated_json=? WHERE attempt_id=?",
            (json.dumps(raw_val, sort_keys=True), tampered_id),
        )
    with pytest.raises(ValueError, match="trusted native admission"):
        retro.refresh_native_projection(
            original_report=original,
            output=tmp_path / "tampered-case.json",
            case_id="bounded",
            case=fresh,
            journal=tampered_journal,
            truth_reader=lambda *_a: "PASS",
        )

    # A forged material_revision in the journal must not match via legacy fallback.
    with sqlite3.connect(journal.path) as conn:
        conn.execute(
            "UPDATE native_attempts SET material_revision=? WHERE attempt_id=?",
            ("0" * 64, attempt_id),
        )
    with pytest.raises(ValueError, match="trusted native admission"):
        retro.refresh_native_projection(
            original_report=original,
            output=tmp_path / "forged-rev.json",
            case_id="bounded",
            case=fresh,
            journal=journal,
            truth_reader=lambda *_a: "PASS",
        )


def test_post_1651_window_bounded_receipt_verifies_blocks_redispatch_and_filters_report_hash(
    bounded, tmp_path, monkeypatch
):
    repo, _git, make, big_bytes = bounded
    row, qualification = make()
    row.update(run_id="orig-1", decision="needs_more_evidence")
    original = tmp_path / "original.json"
    original.write_text(json.dumps({"rows": [row], "summary": {"graded": 0}, "population": 1}))
    report_hash = hashlib.sha256(original.read_bytes()).hexdigest()

    fresh_default = retro.qualify_collected_case(row, repo, qualification)
    fits = _prompt_bytes(_snapshot(fresh_default))
    fresh_tight = retro.qualify_collected_case(
        row, repo, qualification, prompt_byte_limit=fits - 2 * big_bytes + 4096
    )
    bounded_packet = _snapshot(fresh_tight)
    # Confirm this packet actually carries both bytes_ref and bytes_omitted (the #1651-window shape).
    bounded_coll = bounded_packet["ground_truth_evidence"]["collected_evidence"]
    assert any("bytes_ref" in a for a in bounded_coll["acceptance_artifacts"])
    assert any(
        s.get("bytes_omitted") == retro.OMITTED_PROMPT_BOUND for s in bounded_coll["sources"]
    )
    assert any(
        b.get("bytes_omitted") == retro.OMITTED_PROMPT_BOUND for b in bounded_coll["before_sources"]
    )

    # Paid #1651-window receipt (stored under verbatim legacy revision) verifies at default & tight limits.
    paid_journal = retro.NativeAttemptJournal(tmp_path / "window-paid.sqlite")
    _seed_legacy_receipt(
        paid_journal,
        original,
        bounded_packet,
        backend_id="window-paid-1",
        proposal_body=_bounded_proposal("reject_blocker"),
    )
    norm_rev = retro._native_substantive_revision(fresh_default)
    for report_sha256, found in ((report_hash, True), ("0" * 64, False)):
        receipt = paid_journal.verified(
            "bounded", norm_rev, report_sha256=report_sha256, case=fresh_default
        )
        assert (receipt is not None) is found

    for label, case in (("default", fresh_default), ("tight", fresh_tight)):
        refreshed = retro.refresh_native_projection(
            original_report=original,
            output=tmp_path / f"window-refresh-{label}.json",
            case_id="bounded",
            case=case,
            journal=paid_journal,
            truth_reader=lambda *_a: "PASS",
        )
        assert refreshed["native_summary"] == {"graded": 1, "agree": 1, "unknown": 0}

    # Exact-match verified() also respects report_sha256 instead of ignoring it.
    exact_journal = retro.NativeAttemptJournal(tmp_path / "exact-report-hash.sqlite")
    exact_res = exact_journal.reserve("bounded", norm_rev, fresh_default._digest, report_hash)
    assert exact_res["reserved"] is True
    raw = json.dumps(_bounded_proposal("reject_blocker"))
    exact_journal.persist_raw(exact_res["attempt_id"], {"run_id": "exact-1", "output": raw})
    exact_journal.validate(
        exact_res["attempt_id"],
        {
            "role": "adjudicator",
            "backend": "gemini",
            "backend_run_id": "exact-1",
            "raw_output": raw,
            "proposal": _bounded_proposal("reject_blocker"),
            "errors": [],
            "case": _snapshot(fresh_default),
        },
    )
    assert exact_journal.verified("bounded", norm_rev, report_sha256=report_hash) is not None
    assert exact_journal.verified("bounded", norm_rev, report_sha256="0" * 64) is None

    # Abstained #1651-window receipt still blocks duplicate paid dispatch when bytes stay omitted.
    abstain_journal = retro.NativeAttemptJournal(tmp_path / "window-abstain.sqlite")
    _seed_legacy_receipt(
        abstain_journal,
        original,
        bounded_packet,
        backend_id="window-abstain-1",
        proposal_body=_bounded_proposal("needs_more_evidence"),
    )
    monkeypatch.setattr(
        roles.dispatcher, "offload", lambda *_a, **_kw: pytest.fail("duplicate paid LLM dispatch")
    )
    with pytest.raises(ValueError, match="already reserved"):
        retro.admit_collected_retry(
            original_report=original,
            output=tmp_path / "window-dup.json",
            case_id="bounded",
            case=fresh_tight,
            journal=abstain_journal,
            backend="gemini",
            dispatch=True,
            cwd=str(repo),
        )


def test_blob_normalization_rejects_misplaced_or_location_mismatched_bytes_ref(bounded):
    repo, _git, make, _big = bounded
    row, qualification = make()
    fresh = retro.qualify_collected_case(row, repo, qualification)
    base_packet = _snapshot(fresh)
    canonical_rev = retro._native_substantive_revision(base_packet)

    # A bytes_ref placed on a source record (not an acceptance artifact) must not normalize away.
    bad_source = json.loads(json.dumps(base_packet))
    source_rec = bad_source["ground_truth_evidence"]["collected_evidence"]["sources"][0]
    source_rec.pop("bytes_utf8")
    source_rec["bytes_ref"] = "source:" + source_rec["path"]
    assert retro._native_substantive_revision(bad_source) != canonical_rev

    # A bytes_ref on an acceptance artifact whose location does not match the referenced source path
    # must not normalize away even if the referenced source shares the same blob hash.
    bad_ref = json.loads(json.dumps(base_packet))
    coll = bad_ref["ground_truth_evidence"]["collected_evidence"]
    big_src = next(s for s in coll["sources"] if s["path"] == "big.py")
    notes_src = next(s for s in coll["sources"] if s["path"] == "notes.md")
    notes_src["blob_sha"] = big_src["blob_sha"]
    notes_src["sha256"] = big_src["sha256"]
    notes_src["byte_length"] = big_src["byte_length"]
    notes_src["bytes_utf8"] = big_src["bytes_utf8"]
    expected_rev_with_matching_blobs = retro._native_substantive_revision(bad_ref)
    for artifact in coll["acceptance_artifacts"]:
        if artifact["location"] == "git-path:big.py":
            artifact["bytes_ref"] = "source:notes.md"
            break
    assert retro._native_substantive_revision(bad_ref) != expected_rev_with_matching_blobs


def test_legacy_receipt_selection_filters_criterion_provenance_before_binary_ranking(
    bounded, tmp_path, monkeypatch
):
    repo, _git, make, big_bytes = bounded
    row_a, qual_a = make()
    row_a.update(run_id="orig-1", decision="needs_more_evidence")
    original = tmp_path / "original.json"
    original.write_text(json.dumps({"rows": [row_a], "summary": {"graded": 0}, "population": 1}))
    canonical = tmp_path / "canonical.json"
    canonical.write_bytes(original.read_bytes())
    source_hash = hashlib.sha256(original.read_bytes()).hexdigest()

    body_b = BODY + "\n<!-- comment-only provenance B -->\n"
    row_b = json.loads(json.dumps(row_a))
    row_b["inventory_provenance"] = {
        "source_criterion_tasks": body_b,
        "pr_body_sha256": hashlib.sha256(body_b.encode()).hexdigest(),
    }
    qual_b = json.loads(json.dumps(qual_a))
    qual_b["snapshot"]["body"] = body_b

    body_c = BODY + "\n<!-- comment-only provenance C -->\n"
    row_c = json.loads(json.dumps(row_a))
    row_c["inventory_provenance"] = {
        "source_criterion_tasks": body_c,
        "pr_body_sha256": hashlib.sha256(body_c.encode()).hexdigest(),
    }
    qual_c = json.loads(json.dumps(qual_a))
    qual_c["snapshot"]["body"] = body_c

    case_a_wide = retro.qualify_collected_case(row_a, repo, qual_a)
    fits = _prompt_bytes(_snapshot(case_a_wide))
    case_b_tight = retro.qualify_collected_case(
        row_b, repo, qual_b, prompt_byte_limit=fits - 2 * big_bytes + 4096
    )
    case_c = retro.qualify_collected_case(row_c, repo, qual_c)

    # criterion_provenance is not part of the revision, so refresh has to compare it separately.
    assert retro._native_substantive_revision(case_a_wide) == retro._native_substantive_revision(
        case_c
    )
    prov_a = _snapshot(case_a_wide)["ground_truth_evidence"]["criterion_provenance"]
    prov_b = _snapshot(case_b_tight)["ground_truth_evidence"]["criterion_provenance"]
    assert prov_a != prov_b

    # Simulate pre-fix journal state: wide-prompt abstention under provenance A, followed by a
    # tight-prompt binary receipt under provenance B (different legacy raw revisions).
    journal = retro.NativeAttemptJournal(tmp_path / "mixed-provenance.sqlite")
    wide_packet_a = _snapshot(case_a_wide)
    tight_packet_b = _snapshot(case_b_tight)
    assert _legacy_raw_revision(wide_packet_a) != _legacy_raw_revision(tight_packet_b)

    attempt_a, _ = _seed_legacy_receipt(
        journal,
        original,
        wide_packet_a,
        backend_id="legacy-abstain-a",
        proposal_body=_bounded_proposal("needs_more_evidence"),
    )
    attempt_b, _ = _seed_legacy_receipt(
        journal,
        original,
        tight_packet_b,
        backend_id="legacy-binary-b",
        proposal_body=_bounded_proposal("reject_blocker"),
    )

    monkeypatch.setattr(
        retro.feedback,
        "role_cost_report",
        lambda *_a, **_k: {"status": "unmeasured", "cost_usd": None},
    )

    # Refreshing provenance A must select A's matching abstention (ungraded projection), not
    # fail because B's binary receipt ranked ahead of it.
    refreshed_a = retro.refresh_native_projection(
        original_report=original,
        output=tmp_path / "refresh-a.json",
        case_id="bounded",
        case=case_a_wide,
        journal=journal,
        truth_reader=lambda *_a: "PASS",
    )
    assert refreshed_a["native_summary"] == {"graded": 0, "agree": 0, "unknown": 1}
    proj_a = refreshed_a["rows"][0]["native_projection"]
    assert proj_a["attempt_id"] == attempt_a
    assert proj_a["trusted"] is True
    assert proj_a["decision"] is None

    # Cohort refresh and publication for provenance A must also succeed cleanly.
    cohort_a = retro.refresh_native_cohort(
        original_report=original,
        output=tmp_path / "cohort-a.json",
        cases={"bounded": case_a_wide},
        journal=journal,
        expected_source_hash=source_hash,
        truth_reader=lambda *_a: "PASS",
    )
    assert cohort_a["native_summary"]["graded"] == 0
    assert cohort_a["native_summary"]["unknown"] == 1
    assert cohort_a["native_receipt_scope"]["selected_contract_checked"] == [attempt_a]
    assert cohort_a["native_receipt_scope"]["retained_ungraded_history"] == [attempt_b]

    published_a = retro.publish_native_cohort(
        original_report=original,
        canonical_path=canonical,
        cases={"bounded": case_a_wide},
        journal=journal,
        expected_source_hash=source_hash,
        expected_canonical_hash=hashlib.sha256(canonical.read_bytes()).hexdigest(),
        truth_reader=lambda *_a: "PASS",
        lock_path=tmp_path / ".orchestrator-mirror.publish.lock",
    )
    assert published_a["summary"]["graded"] == 0
    assert published_a["native_publication"]["native_attempt_ids"] == sorted([attempt_a, attempt_b])

    # Refreshing provenance B must select B's binary receipt and grade it.
    refreshed_b = retro.refresh_native_projection(
        original_report=original,
        output=tmp_path / "refresh-b.json",
        case_id="bounded",
        case=case_b_tight,
        journal=journal,
        truth_reader=lambda *_a: "PASS",
    )
    assert refreshed_b["native_summary"] == {"graded": 1, "agree": 1, "unknown": 0}
    assert refreshed_b["rows"][0]["native_projection"]["attempt_id"] == attempt_b

    # Refreshing an unrelated provenance C must still fail closed with complete task contract error.
    with pytest.raises(ValueError, match="complete task contract"):
        retro.refresh_native_projection(
            original_report=original,
            output=tmp_path / "refresh-c.json",
            case_id="bounded",
            case=case_c,
            journal=journal,
            truth_reader=lambda *_a: "PASS",
        )

    # When both an abstention and a binary receipt share provenance A, binary is still preferred.
    same_prov_journal = retro.NativeAttemptJournal(tmp_path / "same-provenance.sqlite")
    case_a_tight = retro.qualify_collected_case(
        row_a, repo, qual_a, prompt_byte_limit=fits - 2 * big_bytes + 4096
    )
    _seed_legacy_receipt(
        same_prov_journal,
        original,
        _snapshot(case_a_wide),
        backend_id="same-prov-abstain",
        proposal_body=_bounded_proposal("needs_more_evidence"),
    )
    same_prov_bin, _ = _seed_legacy_receipt(
        same_prov_journal,
        original,
        _snapshot(case_a_tight),
        backend_id="same-prov-binary",
        proposal_body=_bounded_proposal("reject_blocker"),
    )
    refreshed_same = retro.refresh_native_projection(
        original_report=original,
        output=tmp_path / "refresh-same-prov.json",
        case_id="bounded",
        case=case_a_wide,
        journal=same_prov_journal,
        truth_reader=lambda *_a: "PASS",
    )
    assert refreshed_same["native_summary"] == {"graded": 1, "agree": 1, "unknown": 0}
    assert refreshed_same["rows"][0]["native_projection"]["attempt_id"] == same_prov_bin


def test_legacy_replay_bearing_receipt_uses_historical_replay_projection(bounded, tmp_path):
    import adjudicator_replay as replay

    repo, _git, make, _big = bounded
    row, qualification = make()
    row.update(run_id="orig-1", decision="needs_more_evidence")
    original = tmp_path / "original.json"
    original.write_text(json.dumps({"rows": [row]}))
    sha = row["packet"]["ground_truth_evidence"]["head_sha"]

    material = {
        "original_case_id": "bounded",
        "evaluated_sha": sha,
        "runner": {"path": "selftest", "sha256": "a" * 64},
        "tests": ["control"],
    }

    def make_replay_token(run_entropy: str) -> replay.ReplayEvidence:
        payload = {
            **material,
            "material_evidence": material,
            "replay_id": run_entropy,
            "stdout": f"output-{run_entropy}",
        }
        return replay.ReplayEvidence(
            replay._ISSUER,
            payload,
            replay._digest(material),
            hashlib.sha256(replay._canonical(payload)).hexdigest(),
        )

    case_run_1 = retro.qualify_collected_case(
        row, repo, qualification, replay_receipt=make_replay_token("run-1")
    )
    case_run_2 = retro.qualify_collected_case(
        row, repo, qualification, replay_receipt=make_replay_token("run-2")
    )
    legacy_packet = _pre_bounding_packet(_snapshot(case_run_1))
    assert legacy_packet["ground_truth_evidence"]["collected_evidence"]["execution_replays"]

    # Confirm the test oracle matches historical replay projection (ignoring replay entropy).
    legacy_packet_2 = _pre_bounding_packet(_snapshot(case_run_2))
    assert _legacy_raw_revision(legacy_packet) == _legacy_raw_revision(legacy_packet_2)
    assert _legacy_raw_revision(legacy_packet) == retro._legacy_native_substantive_revision(
        legacy_packet
    )

    journal = retro.NativeAttemptJournal(tmp_path / "replay-legacy.sqlite")
    _seed_legacy_receipt(
        journal,
        original,
        legacy_packet,
        backend_id="legacy-replay-paid-1",
        proposal_body=_bounded_proposal("reject_blocker"),
    )
    refreshed = retro.refresh_native_projection(
        original_report=original,
        output=tmp_path / "replay-refreshed.json",
        case_id="bounded",
        case=case_run_2,
        journal=journal,
        truth_reader=lambda *_a: "PASS",
    )
    assert refreshed["native_summary"] == {"graded": 1, "agree": 1, "unknown": 0}


def test_an_abstention_on_cut_evidence_can_be_judged_again_when_it_is_restored(
    bounded, tmp_path, monkeypatch
):
    repo, _git, make, big_bytes = bounded
    row, qualification = make()
    row.update(run_id="orig-1", decision="needs_more_evidence")
    original = tmp_path / "original.json"
    original.write_text(json.dumps({"rows": [row]}))
    report_hash = hashlib.sha256(original.read_bytes()).hexdigest()

    fresh_full = retro.qualify_collected_case(row, repo, qualification)
    fits = _prompt_bytes(_snapshot(fresh_full))
    fresh_cut = retro.qualify_collected_case(
        row, repo, qualification, prompt_byte_limit=fits - 2 * big_bytes + 4096
    )
    cut_packet = _snapshot(fresh_cut)
    cut_coll = cut_packet["ground_truth_evidence"]["collected_evidence"]
    assert any(s.get("bytes_omitted") == retro.OMITTED_PROMPT_BOUND for s in cut_coll["sources"])
    full_coll = _snapshot(fresh_full)["ground_truth_evidence"]["collected_evidence"]
    assert all("bytes_utf8" in s for s in full_coll["sources"])

    journal = retro.NativeAttemptJournal(tmp_path / "cut-abstain.sqlite")
    _seed_legacy_receipt(
        journal,
        original,
        cut_packet,
        backend_id="legacy-cut-abstain-1",
        proposal_body=_bounded_proposal("needs_more_evidence"),
    )

    norm_rev = retro._native_substantive_revision(fresh_full)
    # Reserving the still-cut case remains blocked because none of the omitted bytes were restored.
    still_cut = journal.reserve(
        "bounded",
        norm_rev,
        fresh_cut._digest,
        report_hash,
        await_start=True,
        case=fresh_cut,
    )
    assert still_cut["reserved"] is False

    # Reserving the full case succeeds because it restores bytes the old abstention omitted.
    reservation = journal.reserve(
        "bounded",
        norm_rev,
        fresh_full._digest,
        report_hash,
        await_start=True,
        case=fresh_full,
    )
    assert reservation["reserved"] is True
    assert journal.release_unstarted(reservation["attempt_id"]) is True

    # End-to-end admit_collected_retry also dispatches the restored full case.
    dispatched: list[str] = []

    def offload_verdict(*_args, **kwargs):
        dispatched.append("offload")
        response = {
            "exit": 0,
            "run_id": "restored-verdict-1",
            "output": json.dumps(_bounded_proposal("reject_blocker")),
        }
        kwargs["attempt_started_callback"]({"run_id": response["run_id"]})
        kwargs["attempt_receipt_callback"](response)
        return {**response, "attempt_receipt_callback_called": True}

    monkeypatch.setattr(roles.dispatcher, "offload", offload_verdict)
    monkeypatch.setattr(roles.feedback, "record_role_run", lambda **_kw: None)
    projection = retro.admit_collected_retry(
        original_report=original,
        output=tmp_path / "restored-retry.json",
        case_id="bounded",
        case=fresh_full,
        journal=journal,
        backend="gemini",
        dispatch=True,
        cwd=str(repo),
    )
    assert dispatched == ["offload"]
    assert projection["result"]["proposal"]["decision"] == "reject_blocker"


@pytest.mark.parametrize("prior_kind", ["reject_blocker", "uphold_blocker", "malformed"])
def test_an_old_verdict_still_blocks_a_repeat(bounded, tmp_path, prior_kind):
    repo, _git, make, big_bytes = bounded
    row, qualification = make()
    row.update(run_id="orig-1", decision="needs_more_evidence")
    original = tmp_path / "original.json"
    original.write_text(json.dumps({"rows": [row]}))
    report_hash = hashlib.sha256(original.read_bytes()).hexdigest()

    fresh_full = retro.qualify_collected_case(row, repo, qualification)
    fits = _prompt_bytes(_snapshot(fresh_full))
    fresh_cut = retro.qualify_collected_case(
        row, repo, qualification, prompt_byte_limit=fits - 2 * big_bytes + 4096
    )
    cut_packet = _snapshot(fresh_cut)

    journal = retro.NativeAttemptJournal(tmp_path / f"old-verdict-{prior_kind}.sqlite")
    if prior_kind == "malformed":
        proposal_body, errors = None, ["malformed json output"]
    else:
        proposal_body, errors = _bounded_proposal(prior_kind), []
    attempt_id, _legacy_rev = _seed_legacy_receipt(
        journal,
        original,
        cut_packet,
        backend_id=f"legacy-{prior_kind}-1",
        proposal_body=proposal_body,
        errors=errors,
    )

    norm_rev = retro._native_substantive_revision(fresh_full)
    with sqlite3.connect(journal.path) as conn:
        conn.row_factory = sqlite3.Row
        stored_row = dict(
            conn.execute(
                "SELECT attempt_id,material_revision,case_digest,validated_json "
                "FROM native_attempts WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
        )
    assert retro._blocks_native_revision(stored_row, norm_rev, case=fresh_full) is True
    reservation = journal.reserve(
        "bounded",
        norm_rev,
        fresh_full._digest,
        report_hash,
        await_start=True,
        case=fresh_full,
    )
    assert reservation["reserved"] is False


def _make_unchanged_acceptance_case(tmp_path):
    """Build a repo with modified big.py, added notes.md, and unchanged 6,734-byte AGENTS.md."""
    repo = tmp_path / "repo_unchanged"
    repo.mkdir()
    env = {key: value for key, value in os.environ.items() if key not in retro._GIT_LOCATION_VARS}

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], env=env, text=True)

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    big = "".join(f"line_{n:05d} = {n}\n" for n in range(400))
    agents_header = "# AGENTS.md\n"
    agents_body = agents_header + ("policy rule line.\n" * 400)
    agents_text = agents_body[:6733] + "\n"
    assert len(agents_text.encode("utf-8")) == 6734
    (repo / "big.py").write_text(big, encoding="utf-8")
    (repo / "AGENTS.md").write_text(agents_text, encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD").strip()
    (repo / "big.py").write_text(
        big.replace("line_00007 = 7\n", "line_00007 = 70\n"), encoding="utf-8"
    )
    (repo / "notes.md").write_text("Evidence note.\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "evaluated")
    sha = git("rev-parse", "HEAD").strip()
    patch = git("diff", base, sha)
    changed_paths = ["big.py", "notes.md"]
    acceptance_paths = ["big.py", "notes.md", "AGENTS.md"]
    assert "AGENTS.md" not in patch

    row = {
        "case_id": "unchanged-acceptance",
        "run_id": "orig-unchanged-1",
        "decision": "needs_more_evidence",
        "target": "owner/repo#2323",
        "packet": {
            "target": "owner/repo#2323",
            "disputed_finding": {"body": "Blocker text.", "decision": {"evaluated_sha": sha}},
            "ground_truth_evidence": {
                "head_sha": sha,
                "merge_sha": sha,
                "diff_summary": [{"path": path} for path in changed_paths],
                "diff_patch": {"revision": sha, "text": patch},
                "gate_runs": ["gate-run"],
            },
        },
        "collection_requirements": {
            "source_paths": list(changed_paths),
            "acceptance": [
                {"criterion": text, "location": f"git-path:{path}"}
                for text in CRITERIA
                for path in acceptance_paths
            ],
        },
        "inventory_provenance": {
            "source_criterion_tasks": BODY,
            "pr_body_sha256": hashlib.sha256(BODY.encode()).hexdigest(),
        },
    }
    qualification = {
        "comparison_base": base,
        "snapshot": {"number": 2323, "headRefOid": sha, "body": BODY},
        "criterion_mapping": [
            {
                "criterion": text,
                "evidence_locations": [f"git-path:{path}" for path in acceptance_paths],
                "unknowns": [],
            }
            for text in CRITERIA
        ],
    }
    return repo, row, qualification


def test_unrecoverable_acceptance_artifact_omission_changes_revision_and_allows_retry_when_restored(
    tmp_path, monkeypatch
):
    repo, row, qualification = _make_unchanged_acceptance_case(tmp_path)
    original = tmp_path / "original.json"
    original.write_text(json.dumps({"rows": [row]}), encoding="utf-8")
    report_hash = hashlib.sha256(original.read_bytes()).hexdigest()

    # Low byte_limit omits unchanged AGENTS.md (6,734 bytes) which is absent from diff_patch & sources.
    omitted_case = retro.qualify_collected_case(row, repo, qualification, byte_limit=1024)
    restored_case = retro.qualify_collected_case(row, repo, qualification)

    omitted_snap = _snapshot(omitted_case)
    restored_snap = _snapshot(restored_case)
    omitted_coll = omitted_snap["ground_truth_evidence"]["collected_evidence"]
    restored_coll = restored_snap["ground_truth_evidence"]["collected_evidence"]
    assert "AGENTS.md" not in {s["path"] for s in omitted_coll["sources"]}
    assert "AGENTS.md" not in omitted_snap["ground_truth_evidence"]["diff_patch"]["text"]
    omitted_agents = [
        a for a in omitted_coll["acceptance_artifacts"] if a["location"] == "git-path:AGENTS.md"
    ]
    restored_agents = [
        a for a in restored_coll["acceptance_artifacts"] if a["location"] == "git-path:AGENTS.md"
    ]
    assert omitted_agents and all(
        a.get("bytes_omitted") == retro.OMITTED_OVER_LIMIT and "bytes_utf8" not in a
        for a in omitted_agents
    )
    assert restored_agents and all(
        len(a["bytes_utf8"].encode("utf-8")) == 6734 for a in restored_agents
    )

    # (1) Omitting an unchanged criterion-mapped acceptance artifact absent from diff_patch must
    # produce a distinct normalized revision from supplying its 6,734 bytes, and (2) after a
    # normalized-revision needs_more_evidence abstention on the omitted case, restoring AGENTS.md
    # must permit NativeAttemptJournal.reserve and admit_collected_retry to dispatch a retry.
    omitted_rev = retro._native_substantive_revision(omitted_case)
    restored_rev = retro._native_substantive_revision(restored_case)

    journal = retro.NativeAttemptJournal(tmp_path / "unchanged-abstain.sqlite")
    dispatched: list[str] = []

    def offload_abstain(*_args, **kwargs):
        dispatched.append("abstain")
        response = {
            "exit": 0,
            "run_id": "norm-omitted-abstain-1",
            "output": json.dumps(_bounded_proposal("needs_more_evidence")),
        }
        kwargs["attempt_started_callback"]({"run_id": response["run_id"]})
        kwargs["attempt_receipt_callback"](response)
        return {**response, "attempt_receipt_callback_called": True}

    monkeypatch.setattr(roles.dispatcher, "offload", offload_abstain)
    monkeypatch.setattr(roles.feedback, "record_role_run", lambda **_kw: None)
    retro.admit_collected_retry(
        original_report=original,
        output=tmp_path / "first-abstain.json",
        case_id="unchanged-acceptance",
        case=omitted_case,
        journal=journal,
        backend="gemini",
        dispatch=True,
        cwd=str(repo),
    )
    assert dispatched == ["abstain"]

    # Still-omitted case remains blocked.
    still_omitted = journal.reserve(
        "unchanged-acceptance",
        omitted_rev,
        omitted_case._digest,
        report_hash,
        await_start=True,
        case=omitted_case,
    )
    assert still_omitted["reserved"] is False

    # Restoring AGENTS.md must yield a distinct revision AND permit re-reserving.
    restored_res = journal.reserve(
        "unchanged-acceptance",
        restored_rev,
        restored_case._digest,
        report_hash,
        await_start=True,
        case=restored_case,
    )
    assert omitted_rev != restored_rev and restored_res["reserved"] is True, (
        f"omitted_rev={omitted_rev} restored_rev={restored_rev} "
        f"reserved={restored_res['reserved']}"
    )
    assert journal.release_unstarted(restored_res["attempt_id"]) is True

    # admit_collected_retry dispatches the restored retry end-to-end.
    def offload_verdict(*_args, **kwargs):
        dispatched.append("verdict")
        response = {
            "exit": 0,
            "run_id": "norm-restored-verdict-1",
            "output": json.dumps(_bounded_proposal("reject_blocker")),
        }
        kwargs["attempt_started_callback"]({"run_id": response["run_id"]})
        kwargs["attempt_receipt_callback"](response)
        return {**response, "attempt_receipt_callback_called": True}

    monkeypatch.setattr(roles.dispatcher, "offload", offload_verdict)
    projection = retro.admit_collected_retry(
        original_report=original,
        output=tmp_path / "restored-retry.json",
        case_id="unchanged-acceptance",
        case=restored_case,
        journal=journal,
        backend="gemini",
        dispatch=True,
        cwd=str(repo),
    )
    assert dispatched == ["abstain", "verdict"]
    assert projection["result"]["proposal"]["decision"] == "reject_blocker"

    # After a binary verdict on the omitted case, restoring bytes must still be blocked.
    binary_journal = retro.NativeAttemptJournal(tmp_path / "unchanged-binary.sqlite")
    retro.admit_collected_retry(
        original_report=original,
        output=tmp_path / "omitted-binary.json",
        case_id="unchanged-acceptance",
        case=omitted_case,
        journal=binary_journal,
        backend="gemini",
        dispatch=True,
        cwd=str(repo),
    )
    blocked_after_binary = binary_journal.reserve(
        "unchanged-acceptance",
        restored_rev,
        restored_case._digest,
        report_hash,
        await_start=True,
        case=restored_case,
    )
    assert blocked_after_binary["reserved"] is False
    assert blocked_after_binary["state"] == "validated_binary"

    # (3) An omission that a complete, unclipped diff_patch and the other side rebuild still
    # normalizes to the same revision as supplying its bytes and blocks duplicate retries.
    bounded_recoverable = retro.qualify_collected_case(
        row, repo, qualification, prompt_byte_limit=_prompt_bytes(restored_snap) - 1
    )
    bounded_coll = _snapshot(bounded_recoverable)["ground_truth_evidence"]["collected_evidence"]
    assert any(
        s["path"] == "big.py" and s.get("bytes_omitted") == retro.OMITTED_PROMPT_BOUND
        for s in bounded_coll["before_sources"]
    )
    assert retro._native_substantive_revision(bounded_recoverable) == restored_rev
    recoverable_journal = retro.NativeAttemptJournal(tmp_path / "recoverable-abstain.sqlite")
    monkeypatch.setattr(roles.dispatcher, "offload", offload_abstain)
    retro.admit_collected_retry(
        original_report=original,
        output=tmp_path / "recoverable-abstain.json",
        case_id="unchanged-acceptance",
        case=bounded_recoverable,
        journal=recoverable_journal,
        backend="gemini",
        dispatch=True,
        cwd=str(repo),
    )
    with pytest.raises(ValueError, match="already reserved"):
        retro.admit_collected_retry(
            original_report=original,
            output=tmp_path / "recoverable-dup.json",
            case_id="unchanged-acceptance",
            case=restored_case,
            journal=recoverable_journal,
            backend="gemini",
            dispatch=True,
            cwd=str(repo),
        )


def test_omission_normalization_respects_clipped_shortened_and_source_supplied_recoverability(
    tmp_path,
):
    repo, row, qualification = _make_unchanged_acceptance_case(tmp_path)
    full_packet = _snapshot(retro.qualify_collected_case(row, repo, qualification))
    full_rev = retro._native_substantive_revision(full_packet)

    # An omitted acceptance_artifact whose bytes are supplied by a matching sources record is
    # recoverable even without diff_patch.
    from_source = json.loads(json.dumps(full_packet))
    from_source["ground_truth_evidence"].pop("diff_patch")
    for artifact in from_source["ground_truth_evidence"]["collected_evidence"][
        "acceptance_artifacts"
    ]:
        if artifact["location"] == "git-path:big.py":
            artifact.pop("bytes_ref", None)
            artifact.pop("bytes_utf8", None)
            artifact["bytes_omitted"] = retro.OMITTED_OVER_LIMIT
    assert retro._native_substantive_revision(from_source) == full_rev

    # A clipped/omitted diff_patch cannot make a changed source omission recoverable.
    for mutate_patch in (
        lambda p: p.update({"truncated": True}),
        lambda p: (p.pop("text", None), p.update({"text_omitted": retro.OMITTED_CLIPPED_PATCH})),
        lambda p: p.update({"text": retro.OMITTED_CLIPPED_PATCH}),
        lambda p: p.update(
            {"shortened_lines": [{"path": "big.py", "diff_line": 5, "bytes": 9999}]}
        ),
    ):
        clipped = json.loads(json.dumps(full_packet))
        mutate_patch(clipped["ground_truth_evidence"]["diff_patch"])
        clipped_rev_supplied = retro._native_substantive_revision(clipped)
        clipped_omitted = json.loads(json.dumps(clipped))
        for src in clipped_omitted["ground_truth_evidence"]["collected_evidence"]["sources"]:
            if src["path"] == "big.py":
                src.pop("bytes_utf8")
                src["bytes_omitted"] = retro.OMITTED_PROMPT_BOUND
        assert retro._native_substantive_revision(clipped_omitted) != clipped_rev_supplied

    # A binary diff hunk ("Binary files ... differ") cannot make an omitted blob recoverable.
    binary_diff = json.loads(json.dumps(full_packet))
    binary_diff["ground_truth_evidence"]["diff_patch"]["text"] = (
        "diff --git a/big.py b/big.py\n"
        "index 1111111..2222222 100644\n"
        "Binary files a/big.py and b/big.py differ\n"
    )
    binary_supplied_rev = retro._native_substantive_revision(binary_diff)
    binary_omitted = json.loads(json.dumps(binary_diff))
    for src in binary_omitted["ground_truth_evidence"]["collected_evidence"]["sources"]:
        if src["path"] == "big.py":
            src.pop("bytes_utf8")
            src["bytes_omitted"] = retro.OMITTED_NOT_UTF8
    assert retro._native_substantive_revision(binary_omitted) != binary_supplied_rev


def _stored_revision_1660(packet: dict) -> str:
    """The revision the #1660 normalizer stored: every known omission marker stripped."""
    stripped = json.loads(json.dumps(packet))
    collection = stripped["ground_truth_evidence"]["collected_evidence"]
    for section in ("sources", "before_sources", "acceptance_artifacts"):
        for item in collection[section]:
            for key in ("bytes_utf8", "bytes_ref", "bytes_omitted"):
                item.pop(key, None)
    return _legacy_raw_revision(stripped)


def _stored_revision_2328(packet: dict) -> str:
    """The revision the #2328 normalizer stored: a marker stays only on a path the patch never names."""
    stripped = json.loads(json.dumps(packet))
    ground = stripped["ground_truth_evidence"]
    for section in ("sources", "before_sources", "acceptance_artifacts"):
        for item in ground["collected_evidence"][section]:
            path = item.get("path") or item["location"].removeprefix("git-path:")
            keys = ["bytes_utf8", "bytes_ref"]
            if f"+++ b/{path}\n" in ground["diff_patch"]["text"]:
                keys.append("bytes_omitted")
            for key in keys:
                item.pop(key, None)
    return _legacy_raw_revision(stripped)


def _seed_abstention(journal, case, revision: str, report_hash: str, backend_id: str) -> None:
    packet = _snapshot(case)
    case_id = packet["ground_truth_evidence"]["qualification"]["case_id"]
    proposal = _bounded_proposal("needs_more_evidence")
    reservation = journal.reserve(case_id, revision, case._digest, report_hash, case=packet)
    assert reservation["reserved"] is True
    raw = json.dumps(proposal)
    journal.persist_raw(reservation["attempt_id"], {"run_id": backend_id, "output": raw})
    journal.validate(
        reservation["attempt_id"],
        {
            "backend_run_id": backend_id,
            "raw_output": raw,
            "proposal": proposal,
            "errors": [],
            "case": packet,
        },
    )


def _reserve(journal, case, report_hash: str) -> dict:
    packet = _snapshot(case)
    return journal.reserve(
        packet["ground_truth_evidence"]["qualification"]["case_id"],
        retro._native_substantive_revision(case),
        case._digest,
        report_hash,
        await_start=True,
        case=case,
    )


def test_a_hunk_does_not_make_the_unchanged_lines_of_an_omitted_blob_recoverable(bounded, tmp_path):
    """#2403: the patch shows 7 of big.py's 2000 lines, so with neither full side supplied an
    abstention may be retried once the bytes are back."""
    repo, _git, make, big_bytes = bounded
    row, qualification = make()
    full = retro.qualify_collected_case(row, repo, qualification)
    fits = _prompt_bytes(_snapshot(full))
    no_before = retro.qualify_collected_case(row, repo, qualification, prompt_byte_limit=fits - 1)
    neither_side = retro.qualify_collected_case(
        row, repo, qualification, prompt_byte_limit=fits - 2 * big_bytes + 4096
    )
    patch = _snapshot(neither_side)["ground_truth_evidence"]["diff_patch"]
    assert "line_00007" in patch["text"] and "line_01500" not in patch["text"]

    revision = retro._native_substantive_revision
    assert revision(neither_side) != revision(full)
    # The before bytes are the supplied after bytes minus the complete patch: still one revision.
    assert revision(no_before) == revision(full)

    journal = retro.NativeAttemptJournal(tmp_path / "neither.sqlite")
    _seed_abstention(journal, neither_side, revision(neither_side), "report", "neither-1")
    assert _reserve(journal, neither_side, "report")["reserved"] is False
    assert _reserve(journal, full, "report")["reserved"] is True

    # The other direction buys nothing: a smaller packet holds no evidence the abstention lacked.
    journal = retro.NativeAttemptJournal(tmp_path / "full.sqlite")
    _seed_abstention(journal, full, revision(full), "report", "full-1")
    assert _reserve(journal, neither_side, "report")["reserved"] is False


@pytest.mark.parametrize("stored_revision", [_stored_revision_1660, _stored_revision_2328])
@pytest.mark.parametrize("omitted_path", ["AGENTS.md", "big.py"])
def test_an_abstention_stored_by_an_earlier_normalizer_blocks_only_the_unchanged_packet(
    tmp_path, monkeypatch, stored_revision, omitted_path
):
    """#2403: an earlier normalizer's key for an omitted packet must neither refuse the restored
    packet nor let the unchanged one be paid for twice."""
    repo, row, qualification = _make_unchanged_acceptance_case(tmp_path)
    original = tmp_path / "original.json"
    original.write_text(json.dumps({"rows": [row]}), encoding="utf-8")
    report_hash = hashlib.sha256(original.read_bytes()).hexdigest()
    restored = retro.qualify_collected_case(row, repo, qualification)
    if omitted_path == "AGENTS.md":
        omitted = retro.qualify_collected_case(row, repo, qualification, byte_limit=6000)
    else:
        big = next(
            item["bytes_utf8"]
            for item in _snapshot(restored)["ground_truth_evidence"]["collected_evidence"][
                "sources"
            ]
            if item["path"] == "big.py"
        )
        omitted = retro.qualify_collected_case(
            row,
            repo,
            qualification,
            prompt_byte_limit=_prompt_bytes(_snapshot(restored)) - 2 * len(big) + 2048,
        )

    journal = retro.NativeAttemptJournal(tmp_path / "earlier.sqlite")
    _seed_abstention(
        journal, omitted, stored_revision(_snapshot(omitted)), report_hash, "earlier-paid-1"
    )
    assert _reserve(journal, omitted, report_hash)["reserved"] is False

    dispatched: list[str] = []

    def offload(*_args, **kwargs):
        dispatched.append("paid")
        response = {
            "exit": 0,
            "run_id": "restored-paid-1",
            "output": json.dumps(_bounded_proposal("reject_blocker")),
        }
        kwargs["attempt_started_callback"]({"run_id": response["run_id"]})
        kwargs["attempt_receipt_callback"](response)
        return {**response, "attempt_receipt_callback_called": True}

    monkeypatch.setattr(roles.dispatcher, "offload", offload)
    monkeypatch.setattr(roles.feedback, "record_role_run", lambda **_kw: None)
    projection = retro.admit_collected_retry(
        original_report=original,
        output=tmp_path / "retry.json",
        case_id="unchanged-acceptance",
        case=restored,
        journal=journal,
        backend="gemini",
        dispatch=True,
        cwd=str(repo),
    )
    assert dispatched == ["paid"]
    assert projection["result"]["proposal"]["decision"] == "reject_blocker"
    # The paid verdict is the one a refresh reads, at either packet size.
    for label, case in (("omitted", omitted), ("restored", restored)):
        refreshed = retro.refresh_native_projection(
            original_report=original,
            output=tmp_path / f"refresh-{label}.json",
            case_id="unchanged-acceptance",
            case=case,
            journal=journal,
            truth_reader=lambda *_a: "PASS",
        )
        assert refreshed["native_summary"]["graded"] == 1


@pytest.mark.parametrize("stored_revision", [_stored_revision_1660, _stored_revision_2328])
def test_an_unreadable_receipt_under_an_earlier_key_still_blocks_its_packet(
    bounded, tmp_path, stored_revision
):
    repo, _git, make, _big = bounded
    row, qualification = make()
    full = retro.qualify_collected_case(row, repo, qualification)
    journal = retro.NativeAttemptJournal(tmp_path / "unreadable.sqlite")
    attempt = journal.reserve("bounded", stored_revision(_snapshot(full)), full._digest, "report")
    journal.persist_raw(attempt["attempt_id"], {"run_id": "unreadable-1", "output": "{}"})
    journal.validate(attempt["attempt_id"], {"errors": ["malformed"], "proposal": None})
    assert _reserve(journal, full, "report")["reserved"] is False


def test_an_omitted_blob_is_rebuilt_only_when_its_hash_proves_it(tmp_path):
    """Whole files carried by the patch, and either side of one from the other plus the patch."""
    env = {key: value for key, value in os.environ.items() if key not in retro._GIT_LOCATION_VARS}
    before = {
        "edit.py": "".join(f"{n}\n" for n in range(40)),
        "gone.py": "-- old\nlast line, no newline",
        "a bé.py": "x\x0cy\nz\n",
    }
    after = {
        "edit.py": before["edit.py"].replace("5\n", "five\n", 1).replace("39\n", "++ 39"),
        "new.py": "first\n\nlast\n",
        "a bé.py": "x\x0cy\nzz\n",
    }

    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], env=env).decode()

    git("init", "-q")
    for files in (before, after):
        for path in before:
            (tmp_path / path).unlink(missing_ok=True)
        for path, text in files.items():
            (tmp_path / path).write_bytes(text.encode())
        git("add", "-A")
        tree = git("write-tree").strip()
        if files is before:
            base = tree
    patch = {"text": git("diff", base, tree)}

    def record(path, text, supplied):
        data = text.encode()
        content = (
            {"bytes_utf8": text} if supplied else {"bytes_omitted": retro.OMITTED_PROMPT_BOUND}
        )
        return {
            "path": path,
            "blob_sha": "a" * 40,
            "sha256": hashlib.sha256(data).hexdigest(),
            "byte_length": len(data),
            **content,
        }

    def available(supplied_before=(), supplied_after=(), diff_patch=patch):
        ground = {
            "diff_patch": diff_patch,
            "collected_evidence": {
                "before_sources": [record(p, t, p in supplied_before) for p, t in before.items()],
                "sources": [record(p, t, p in supplied_after) for p, t in after.items()],
            },
        }
        found = {(key[0], key[2]) for key in retro._available_blobs(ground)}
        return {
            (side, path)
            for side, files in (("before", before), ("after", after))
            for path, text in files.items()
            if (path, hashlib.sha256(text.encode()).hexdigest()) in found
        }

    whole_files = {
        ("before", "gone.py"),
        ("after", "new.py"),
        ("before", "a bé.py"),
        ("after", "a bé.py"),
    }
    both_edits = {("before", "edit.py"), ("after", "edit.py")}
    assert available() == whole_files
    assert available(supplied_before=["edit.py"]) == whole_files | both_edits
    assert available(supplied_after=["edit.py"]) == whole_files | both_edits
    assert available(supplied_after=["edit.py"], diff_patch=None) == {("after", "edit.py")}
    assert available(diff_patch={**patch, "truncated": True}) == set()
    # A patch that does not produce the recorded bytes proves nothing.
    wrong = {"text": patch["text"].replace("+five", "+six")}
    assert available(supplied_before=["edit.py"], diff_patch=wrong) == whole_files | {
        ("before", "edit.py")
    }
