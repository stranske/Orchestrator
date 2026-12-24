"""deliberate-break-verifier restart (owner decision 2026-12-12, option A): the verdict on an agent
PR's head is recorded before merge (break_premerge), and closer:repair's preparer speaks only when
that verdict is hollow, naming the hollow tests."""

import contextlib
import json
import os
import subprocess

import pytest

import break_premerge as bp
import lane_hooks as lh

HOLLOW_GATE = {
    "base": "b" * 40,
    "transcript": json.dumps(
        {
            "check_results": [
                {
                    "type": "deliberate_break",
                    "reason": "candidate tests still pass against the base implementation",
                    "deliberate_break_result": {
                        "verdict": "FAIL_HOLLOW",
                        "hollow_nodes": ["tests/test_a.py::test_x"],
                    },
                }
            ]
        }
    ),
}


def _facts(files, issue="o/r#1"):
    return lambda _pr: {
        "head": "h" * 40,
        "files": files,
        "issue": issue,
        "issue_body": "## Acceptance Criteria\n- x",
    }


def test_premerge_acceptance_uses_state_free_env_and_allow_commands_not_post_merge_defaults(
    tmp_path, monkeypatch
):
    """Adversarial follow-up #1755: the pre-merge break path must match gate_status's isolation."""
    live = tmp_path / "live-closer-state"
    live.mkdir()
    monkeypatch.setenv("ORCH_STATE_DIR", str(live))
    monkeypatch.setenv("ORCH_LOCAL_RUNTIME", str(live / "ledger"))
    monkeypatch.setenv("ORCH_RUNTIME_AC_ALLOW_COMMANDS", "0")

    import provision
    import runtime_ac
    import runtime_ac_gate

    worktree = tmp_path / "wt"
    worktree.mkdir()
    head, base = "h" * 40, "b" * 40

    @contextlib.contextmanager
    def fake_wt(*_a, **_k):
        yield worktree

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", fake_wt)
    monkeypatch.setattr(
        runtime_ac,
        "author_issue_spec",
        lambda *a, **k: {
            "acceptance_criteria": [{"checks": [{"type": "deliberate_break"}]}],
        },
    )

    def fake_run(cmd, *a, **k):
        if cmd[:4] == ["git", "-C", str(worktree), "rev-parse"]:
            out = head if cmd[4] == "HEAD" else base
            return subprocess.CompletedProcess(cmd, 0, out + "\n", "")
        if "merge-base" in cmd:
            return subprocess.CompletedProcess(cmd, 0, base + "\n", "")
        if "diff" in cmd:
            return subprocess.CompletedProcess(cmd, 0, b"src/a.py\0", b"")
        raise AssertionError(cmd)

    monkeypatch.setattr(subprocess, "run", fake_run)

    captured = {}

    def fake_recheck(_spec, _wt, **kwargs):
        captured["allow_command_checks"] = kwargs.get("allow_command_checks")
        captured["ORCH_STATE_DIR"] = os.environ.get("ORCH_STATE_DIR")
        captured["ORCH_LOCAL_RUNTIME"] = os.environ.get("ORCH_LOCAL_RUNTIME")
        return {"transcript": json.dumps({"check_results": []})}

    monkeypatch.setattr(runtime_ac_gate, "recheck_merged", fake_recheck)

    bp._run_gate(
        "o/r#1",
        {"target": "o/r#1", "body": "## Acceptance Criteria\n- x"},
        head,
        base,
        issue_tests=True,
    )

    assert captured["allow_command_checks"] is False, captured
    assert captured["ORCH_STATE_DIR"] != str(live), captured
    assert captured["ORCH_LOCAL_RUNTIME"] != str(live / "ledger"), captured
    assert "runtime-ac-state-free" in (captured["ORCH_STATE_DIR"] or ""), captured


def test_the_repair_preparer_names_hollow_tests_and_is_silent_otherwise(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    bp.record("o/r#2", facts_fn=_facts(["src/a.py"]), gate_fn=lambda *a: HOLLOW_GATE)
    text = lh.deliberate_break_block({"target": "o/r#1", "pr": 2, "paths": ["src/a.py"]})
    assert text and "`tests/test_a.py::test_x`" in text and "o/r#2" in text
    # the generic paragraph is gone: a PR with a PASS verdict draws no arm
    bp.record(
        "o/r#3",
        facts_fn=_facts(["src/a.py"]),
        gate_fn=lambda *a: {
            "transcript": json.dumps(
                {
                    "check_results": [
                        {
                            "type": "deliberate_break",
                            "deliberate_break_result": {"verdict": "PASS"},
                        }
                    ]
                }
            )
        },
    )
    assert lh.deliberate_break_block({"target": "o/r#1", "pr": 3}) is None
    # opener:start has no PR: no verdict to read, no arm
    assert lh.deliberate_break_block({"target": "o/r#1", "issue_body": "x"}) is None


def test_a_pr_with_no_source_file_is_not_applicable_without_a_run(tmp_path, monkeypatch):
    import provision
    import runtime_ac_gate

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    doc = tmp_path / "README.md"
    doc.write_text("before\n")
    base = _git_head(tmp_path)
    doc.write_text("after\n")
    head = _git_head(tmp_path)
    monkeypatch.setattr(
        provision,
        "temporary_exact_head_worktree",
        contextlib.contextmanager(lambda *_a: (yield tmp_path)),
    )

    def must_not_run(*_a, **_kw):
        raise AssertionError("ran the gate on a docs-only PR")

    monkeypatch.setattr(runtime_ac_gate, "recheck_merged", must_not_run)
    facts = _facts([])("o/r#4") | {"head": head, "base_oid": base}
    row = bp.record("o/r#4", facts_fn=lambda _: facts)
    assert row["verdict"] == "NOT_APPLICABLE"


def test_a_test_only_repair_of_a_flagged_delivery_is_run_against_its_pre_delivery_base(
    tmp_path, monkeypatch
):
    """CodeRabbit on #1755: a repair that changes only the hollow tests was exempted before its
    flagged base was resolved, so rerun_outcome could never judge it; and a flag read from a
    post-merge transcript carries no base, so the repair was measured against a base that
    already holds the delivery. Both would starve the trial's outcome reader."""
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    bp._flag("o/r#1", "o/r#7", {"verdict": "FAIL_HOLLOW", "source": "post_merge"}, None)
    seen = {}

    def gate(_pr, _issue, _head, base):
        seen["base"] = base
        return {**HOLLOW_GATE, "base": base}

    row = bp.record(
        "o/r#8",
        trigger="merge",
        facts_fn=_facts(["tests/test_a.py"]),
        gate_fn=gate,
        parent_fn=lambda pr: "p" * 40 if pr == "o/r#7" else None,
    )
    assert row["verdict"] != "NOT_APPLICABLE", row
    assert row["rerun_of"] == "o/r#7" and seen["base"] == "p" * 40
    # an unreadable parent falls back to the merge base (None), never an exception
    row = bp.record(
        "o/r#9",
        trigger="merge",
        facts_fn=_facts(["tests/test_a.py"]),
        gate_fn=gate,
        parent_fn=lambda pr: (_ for _ in ()).throw(RuntimeError("gh down")),
    )
    assert row["rerun_of"] == "o/r#7" and seen["base"] is None


def test_a_spawn_that_cannot_start_leaves_no_reservation(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))

    def broken(*_a, **_k):
        raise OSError("exec failed")

    assert bp.spawn("o/r#5", "a" * 40, env={}, popen=broken).startswith("error")
    assert not list(bp._lock_dir().glob("*.lock"))
    started = []
    assert bp.spawn("o/r#5", "a" * 40, env={}, popen=lambda *a, **k: started.append(a)) == (
        "spawned"
    )
    assert started


def test_post_merge_hollow_on_a_docs_only_pr_does_not_speak(tmp_path, monkeypatch):
    """Pre-wiring PRs are read from the post-merge transcripts, whose verifier predates
    NOT_APPLICABLE: the same source predicate drops their category errors."""
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    root = tmp_path / "runtime-ac"
    root.mkdir()
    doc = {
        "target": "o/r#5",
        "generated_at": 100,
        "check_results": [
            {
                "type": "deliberate_break",
                "reason": "x; 1 of 1 candidate nodes do not discriminate: tests/t.py::test_y",
                "deliberate_break_result": {"verdict": "FAIL_HOLLOW"},
            }
        ],
    }
    (root / "post-merge-abc.txt").write_text(json.dumps(doc, indent=2))
    noop = lambda *a, **k: None  # noqa: E731
    docs_only = bp.repair_block({"target": "o/r#1", "pr": 5, "paths": ["README.md"]}, spawn_fn=noop)
    assert docs_only is None
    # A hollow verdict from before rule 2 judged tests the PR never wrote: it is judged again.
    spawned = []
    with_source = bp.repair_block(
        {"target": "o/r#1", "pr": 5, "paths": ["src/a.py"]},
        spawn_fn=lambda *a, **k: spawned.append(a),
    )
    assert with_source is None and spawned == [("o/r#5",)]


def test_a_hollow_verdict_from_an_older_rule_is_judged_again_not_flagged(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    old = {"kind": "verdict", "ts": 1.0, "pr": "o/r#5", "head": "a" * 40, "source": "premerge"}
    old |= {"verdict": "PASS", "node_verdict": "FAIL_HOLLOW_NODES", "hollow_nodes": ["t.py::t"]}
    bp._append(dict(old))
    popen = lambda *a, **k: None  # noqa: E731
    context = {"target": "o/r#1", "pr": 5}
    assert bp.repair_block(context, spawn_fn=lambda *a, **k: None) is None
    assert bp.spawn("o/r#5", "a" * 40, popen=popen) == "spawned"
    bp._append(old | {"ts": 2.0, "verdict": "FAIL_HOLLOW", "rule": bp.RULE})
    assert bp.spawn("o/r#5", "a" * 40, popen=popen) == "recorded"
    assert "`t.py::t`" in (bp.repair_block(context) or "")
    assert bp.show()["flags_current_rule"] == 1


@pytest.mark.parametrize(
    ("added", "verdict"),
    [
        ("def test_new():\n    assert True\n", "FAIL_HOLLOW"),
        (
            "def test_new():\n    assert True\n\n\n" "def test_proof():\n    assert value() == 2\n",
            "PASS",
        ),
    ],
)
def test_the_real_check_flags_a_pr_whose_tests_prove_nothing(tmp_path, monkeypatch, added, verdict):
    """End to end through runtime_ac and local_verify: only the checkout is supplied. A guard test
    beside a proving one is no flag; a PR with only the guard is."""
    import provision

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "conftest.py").write_text(
        "import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).parent))\n"
    )
    (repo / "source.py").write_text("def value():\n    return 1\n")
    base = _git_head(repo)
    (repo / "source.py").write_text("def value():\n    return 2\n")
    (repo / "tests" / "test_new.py").write_text("from source import value\n\n\n" + added)
    head = _git_head(repo)
    monkeypatch.setattr(
        provision,
        "temporary_exact_head_worktree",
        contextlib.contextmanager(lambda *_a: (yield repo)),
    )
    facts = {"head": head, "issue": None, "issue_body": "", "base_oid": base}
    row = bp.record("o/r#9", head, facts_fn=lambda _pr: facts, path=tmp_path / "rows.jsonl")
    assert row["verdict"] == verdict, row
    assert bp.is_hollow(row) is (verdict == "FAIL_HOLLOW")
    assert row["hollow_nodes"] == ["tests/test_new.py::test_new"] and row["rule"] == bp.RULE


def test_the_restarted_hook_splits_evenly_counts_from_its_epoch_and_reads_the_rerun(tmp_path):
    hook, cap = lh.DBV_RESTART
    sides = [lh.arm(hook, cap, f"o/r#{n}") for n in range(2000)]
    share = sides.count("invoke") / len(sides)
    assert 0.45 < share < 0.55, share
    other = [lh.arm(hook, "runtime-ac-checks", f"o/r#{n}") for n in range(2000)]
    assert other.count("invoke") / len(other) > 0.75  # the override is per capability
    epoch = lh.ARM_EPOCHS[lh.DBV_RESTART]
    ledger = {
        cap: {
            "event_history": [
                {
                    "timestamp": epoch - 10,
                    "metadata": {"lane_hook": hook, "arm": "invoke", "target": "o/r#old"},
                },
                {
                    "timestamp": epoch + 10,
                    "metadata": {"lane_hook": hook, "arm": "hold", "target": "o/r#new"},
                },
            ]
        }
    }
    assert [r["target"] for r in lh.arm_records(hook, cap, ledger=ledger)] == ["o/r#new"]
    assert lh.CAPABILITY_OUTCOME_READERS[lh.DBV_RESTART] is lh.break_rerun_outcome
    seen = []
    cmp = lh.compare(
        hook,
        cap,
        ledger=ledger,
        now=epoch + 10**6,
        outcome=lambda t, s: seen.append(t) or True,
    )
    assert seen == ["o/r#new"] and cmp["hold"]["judged"] == 1


def test_the_review_line_prints_the_preregistered_pass_number():
    """Owner rule 2026-12-12: the read is triggered by N judged per arm under a significance bar;
    the date is only a stop rule that prints "condition never arrived: K of N"."""
    hook, cap = lh.DBV_RESTART
    n = lh.PREREGISTERED[lh.DBV_RESTART]["per_arm"]

    def cmp(i, h):
        return {
            "invoke": {"judged": i[1], "success": i[0]},
            "hold": {"judged": h[1], "success": h[0]},
        }

    short = lh.preregistered_readout(hook, cap, cmp((2, 3), (0, 0)), now=0)
    assert short.endswith(f"short (3 and 0 of {n} judged)"), short
    late = lh.preregistered_readout(hook, cap, cmp((2, 3), (0, 9)), now=4 * 10**9)
    assert late.endswith(f"condition never arrived: 3 of {n}"), late
    passed = lh.preregistered_readout(hook, cap, cmp((25, n), (10, n)), now=0)
    assert passed.endswith("PASS") and "p 0.00" in passed, passed
    # no "observed >= effect" condition: a significant smaller uplift still passes, a large
    # non-significant one does not
    assert lh.preregistered_readout(hook, cap, cmp((20, n), (14, n)), now=0).endswith("NOT MET")
    assert lh.preregistered_readout(hook, "runtime-ac-checks", cmp((1, 1), (0, 1))) == ""
    # exact one-sided Fisher, checked against a hand value: 3/10 vs 7/116 -> 0.0325
    assert abs(lh.fisher_one_sided(3, 10, 7, 116) - 0.0325) < 0.0005


def _git_head(repo):
    import subprocess

    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for args in (
        ["add", "-A"],
        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.mark.parametrize("repair", [False, True])
def test_record_selects_tests_from_the_complete_exact_head_diff(tmp_path, monkeypatch, repair):
    import provision
    import runtime_ac_gate

    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    later_test = repo / "tests/test_later.py"
    (repo / "README.md").write_text("initial\n")
    delivery_base = _git_head(repo)
    later_test.write_text("def test_later():\n    assert True\n")
    comparison_base = _git_head(repo)

    first_page = [f"docs/{i:03}.md" for i in range(100)]
    (repo / "docs").mkdir()
    for path in first_page:
        (repo / path).write_text("docs\n")
    if not repair:
        (repo / "src.py").write_text("value = 1\n")
    selected = "tests/test_wide_\tfile.py"
    (repo / selected).write_text("def test_wide():\n    assert True\n")
    head = _git_head(repo)
    later_test.write_text("def test_later():\n    assert False\n")
    newer_head = _git_head(repo)

    @contextlib.contextmanager
    def exact_checkout(_target, requested_head):
        assert requested_head == head
        worktree = tmp_path / "validated-head"
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(worktree), head],
            check=True,
        )
        yield worktree

    def recheck(spec, _worktree, *, base_ref, **_kwargs):
        checks = [c for ac in spec["acceptance_criteria"] for c in ac["checks"]]
        breaks = [c["test_paths"] for c in checks if c["type"] == "deliberate_break"]
        assert breaks == [[f"{selected}::test_wide"]], breaks
        assert base_ref == (delivery_base if repair else comparison_base)
        return HOLLOW_GATE.copy()

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", exact_checkout)
    monkeypatch.setattr(runtime_ac_gate, "recheck_merged", recheck)
    store = tmp_path / "verdicts.jsonl"
    if repair:
        bp._flag("o/r#1", "o/r#2", {**HOLLOW_GATE, "base": delivery_base}, store)
    facts = _facts(first_page)("o/r#3") | {"head": newer_head, "base_oid": comparison_base}
    row = bp.record("o/r#3", head, facts_fn=lambda _: facts, path=store)

    assert row["verdict"] == "FAIL_HOLLOW", row
    persisted = bp.latest("o/r#3", head=head, path=store)
    assert persisted is not None and persisted["tests_from"] == "pr"


def test_only_tests_the_pr_adds_are_judged(tmp_path, monkeypatch):
    """Owner decision 2026-12-23: the four merge-time FAIL_HOLLOW verdicts read by hand judged loosened
    assertions, an issue's whole test file, or a settings-only change, and none justified a send-back.
    """
    import provision
    import runtime_ac
    import runtime_ac_gate

    tests = tmp_path / "tests"
    tests.mkdir()
    (tmp_path / "source.py").write_text("value = 0\n")
    (tests / "test_pin.py").write_text("def test_pin():\n    assert 'v1' == 'v1'\n")
    base = _git_head(tmp_path)
    monkeypatch.setattr(
        provision,
        "temporary_exact_head_worktree",
        contextlib.contextmanager(lambda *_a: (yield tmp_path)),
    )
    seen = {}

    def recheck(spec, _worktree, base_ref, **_kw):
        seen["spec"], seen["base"] = spec, base_ref
        return {"result": "PASS"}

    monkeypatch.setattr(runtime_ac_gate, "recheck_merged", recheck)
    whole_file = (
        "## Acceptance Criteria\n- break `tests/test_pin.py::test_pin` and revert\n"
        "- `pytest tests/test_pin.py` passes"
    )

    def gate(head, body=whole_file, against=base, **kwargs):
        seen.clear()
        issue = {"target": "o/r#1", "body": body, "base_oid": base, **kwargs}
        return bp._run_gate("o/r#2", issue, head, against)

    # Workflows#5954 / #5990: a version bump that only loosens an existing assertion.
    (tests / "test_pin.py").write_text("def test_pin():\n    assert 'v2'.startswith('v')\n")
    (tmp_path / "source.py").write_text("value = 1\n")
    loosened = _git_head(tmp_path)
    assert gate(loosened)["result"] == "NOT_APPLICABLE" and not seen

    # Workflows#5988: the issue names a file full of old tests; only the added one is judged.
    with (tests / "test_pin.py").open("a") as handle:
        handle.write("\n\ndef test_added():\n    assert True\n")
    added = _git_head(tmp_path)
    assert gate(added)["tests_from"] == "pr"
    assert runtime_ac.validate_spec(seen["spec"]) == []
    breaks = [
        c["test_paths"]
        for ac in seen["spec"]["acceptance_criteria"]
        for c in ac["checks"]
        if c["type"] == "deliberate_break"
    ]
    assert breaks == [["tests/test_pin.py::test_pin", "tests/test_pin.py::test_added"]]
    # partitioned-review's pre-registered reading is unchanged
    kept = {"target": "o/r#1", "body": whole_file, "base_oid": base}
    assert bp._run_gate("o/r#2", kept, added, base, issue_tests=True)["tests_from"] == "issue"

    # A repair that rewrites the test its flagged delivery added is judged against the older code.
    (tests / "test_pin.py").write_text(
        (tests / "test_pin.py").read_text().replace("assert True", "assert 1")
    )
    repaired = _git_head(tmp_path)
    assert gate(repaired, base_oid=added, rerun_of="o/r#9")["tests_from"] == "pr"
    assert seen["base"] == base
    assert gate(repaired, base_oid=added, against=added)["result"] == "NOT_APPLICABLE"


def test_an_edited_test_counts_for_the_pr_and_is_never_named_hollow():
    """stranske/Manager-Mosaic#260 proved its fix with new cases on an old test; the two tests it added
    guard valid input and rightly pass on the old code. Judging only added tests called it hollow.
    """
    guard, edited = "tests/t.py::test_guard", "tests/t.py::test_pin"

    def rows(verdict, hollow):
        proof = {"verdict": verdict, "node_verdict": "FAIL_HOLLOW_NODES", "hollow_nodes": hollow}
        return [{"type": "deliberate_break", "deliberate_break_result": proof}]

    only_edited = bp._summarise(rows("PASS", [f"{edited}[v1]"]), [guard])
    assert (only_edited["verdict"], only_edited["hollow_nodes"]) == ("PASS", [])
    assert only_edited["node_verdict"] is None and not bp.is_hollow(only_edited)
    guarded = bp._summarise(rows("PASS", [guard]), [guard])
    assert guarded["hollow_nodes"] == [guard] and not bp.is_hollow(guarded)
    both = bp._summarise(rows("FAIL_HOLLOW", [f"{guard}[a]", edited]), [guard])
    assert (both["verdict"], both["hollow_nodes"]) == ("FAIL_HOLLOW", [f"{guard}[a]"])
    # partitioned-review's reading names every node, as pre-registered
    assert bp._summarise(rows("PASS", [edited]))["hollow_nodes"] == [edited]


@pytest.mark.parametrize(
    ("name", "applicable"),
    [("pyproject.toml", False), ("uv.lock", False), ("package.json", False), ("ci.yml", True)],
)
def test_a_settings_only_change_is_not_applicable(tmp_path, monkeypatch, name, applicable):
    """Doc-Lineage#283 added regression tests for a fix already merged, plus a pytest marker."""
    import provision
    import runtime_ac_gate

    (tmp_path / "tests").mkdir()
    (tmp_path / name).write_text("a: 1\n")
    base = _git_head(tmp_path)
    (tmp_path / name).write_text("a: 2\n")
    (tmp_path / "tests" / "test_new.py").write_text("def test_x():\n    assert True\n")
    head = _git_head(tmp_path)
    monkeypatch.setattr(
        provision,
        "temporary_exact_head_worktree",
        contextlib.contextmanager(lambda *_a: (yield tmp_path)),
    )
    monkeypatch.setattr(runtime_ac_gate, "recheck_merged", lambda *_a, **_k: {"result": "PASS"})
    issue = {"target": "o/r#1", "body": "", "base_oid": base}
    assert (bp._run_gate("o/r#2", issue, head, None)["result"] == "PASS") is applicable


def test_an_issue_with_no_break_obligation_breaks_the_prs_own_changed_tests(tmp_path, monkeypatch):
    """First live day (2026-12-13): 70 of 113 runs were unrunnable because the issue named no break
    obligation, while 44 of those 47 PRs changed both source and Python tests. The gate now
    measures the PR's own tests there."""
    import contextlib

    import provision
    import runtime_ac
    import runtime_ac_gate

    (tmp_path / "tests").mkdir()
    gone = tmp_path / "tests" / "test_gone.py"
    gone.write_text("def test_old():\n    assert False\n")
    base = _git_head(tmp_path)
    gone.unlink()
    (tmp_path / "tests" / "test_new.py").write_text("def test_x():\n    assert True\n")
    (tmp_path / "source.py").write_text("value = 1\n")
    head = _git_head(tmp_path)
    monkeypatch.setattr(
        provision,
        "temporary_exact_head_worktree",
        contextlib.contextmanager(lambda *_a: (yield tmp_path)),
    )
    seen = {}

    def recheck(spec, _worktree, base_ref, **_kw):
        seen["spec"], seen["base"] = spec, base_ref
        return {"result": "PASS"}

    monkeypatch.setattr(runtime_ac_gate, "recheck_merged", recheck)
    no_obligation = {
        "target": "o/r#1",
        "body": "## Acceptance Criteria\n- it works",
        "base_oid": base,
    }
    gate = bp._run_gate("o/r#2", no_obligation, head, base)
    assert gate["tests_from"] == "pr" and seen["base"] == base
    breaks = [
        c
        for ac in seen["spec"]["acceptance_criteria"]
        for c in ac["checks"]
        if c["type"] == "deliberate_break"
    ]
    # deleted test files are dropped; only what exists on the head is measured
    assert [c["test_paths"] for c in breaks] == [["tests/test_new.py::test_x"]]
    assert runtime_ac.validate_spec(seen["spec"]) == []
    # no AC heading at all still falls back
    gate = bp._run_gate("o/r#2", {"target": "o/r#1", "body": "", "base_oid": base}, head, base)
    assert gate["tests_from"] == "pr"
    # an issue-named break wins only for a caller that asks for it
    named = {
        "target": "o/r#1",
        "body": "## Acceptance Criteria\n- break `tests/test_new.py::test_x` and revert",
        "base_oid": base,
    }
    assert bp._run_gate("o/r#2", named, head, head, issue_tests=True)["tests_from"] == "issue"
    # no changed test file: nothing to judge
    (tmp_path / "source.py").write_text("value = 2\n")
    source_only = _git_head(tmp_path)
    bare = {"target": "o/r#1", "body": "", "base_oid": head}
    assert bp._run_gate("o/r#2", bare, source_only, head)["result"] == "NOT_APPLICABLE"
    assert bp.pr_test_files(["a/tests/b.py", "x_test.py", "test_y.py", "tests/c.md", "s.py"]) == [
        "a/tests/b.py",
        "test_y.py",
        "x_test.py",
    ]


def test_a_pr_with_no_linked_issue_is_its_own_target_and_breaks_its_own_tests(
    tmp_path, monkeypatch
):
    """2026-12-14: 48 of 132 verdict rows were UNRUNNABLE "no linked issue", while closer-core keys
    38 of those 41 PRs as their own target (`repo#<pr>`) and draws the closer:repair arm on it. The
    record now keys such a PR on itself, so the flag, the arm and the outcome reader share one key.
    """
    import contextlib

    import provision
    import runtime_ac_gate

    (tmp_path / "tests").mkdir()
    (tmp_path / "source.py").write_text("value = 0\n")
    base = _git_head(tmp_path)
    (tmp_path / "tests" / "test_new.py").write_text("def test_x():\n    assert True\n")
    (tmp_path / "source.py").write_text("value = 1\n")
    head = _git_head(tmp_path)
    monkeypatch.setattr(
        provision,
        "temporary_exact_head_worktree",
        contextlib.contextmanager(lambda *_a: (yield tmp_path)),
    )
    seen = {}

    def recheck(spec, _worktree, base_ref, **_kw):
        seen["spec"] = spec
        proof = {"type": "deliberate_break", "deliberate_break_result": {"verdict": "PASS"}}
        return {"result": "PASS", "transcript": json.dumps({"check_results": [proof]})}

    monkeypatch.setattr(runtime_ac_gate, "recheck_merged", recheck)
    store = tmp_path / "store.jsonl"
    row = bp.record(
        "o/r#9",
        head,
        trigger="merge",
        facts_fn=lambda _pr: {"head": head, "issue": None, "issue_body": "", "base_oid": base},
        path=store,
    )
    assert row["issue"] == "o/r#9" and row["issue_from"] == "pr", row
    assert row.get("tests_from") == "pr", row
    assert row["verdict"] != "UNRUNNABLE", (row.get("reason"), row)
    breaks = [
        c
        for ac in seen["spec"]["acceptance_criteria"]
        for c in ac["checks"]
        if c["type"] == "deliberate_break"
    ]
    assert [c["test_paths"] for c in breaks] == [["tests/test_new.py::test_x"]], breaks


def test_the_fallback_breaks_only_the_test_functions_the_pr_changed(tmp_path, monkeypatch):
    """2026-12-15, stranske/Orchestrator#1853: breaking its three changed test FILES named 84 of 112
    nodes hollow, nearly all tests that predate the PR. Only the test functions it touches run.
    """
    import contextlib

    import provision
    import runtime_ac_gate

    tests = tmp_path / "tests"
    tests.mkdir()
    (tmp_path / "source.py").write_text("value = 0\n")
    old = (
        "import pytest\n\n\n"
        "def helper():\n    return 1\n\n\n"
        "def test_old():\n    assert helper() == 1\n\n\n"
        "class TestBox:\n"
        "    def test_kept(self):\n        assert True\n\n"
        "    def test_edited(self):\n        assert 1\n"
    )
    (tests / "test_mod.py").write_text(old)
    base = _git_head(tmp_path)
    new = old.replace("        assert 1\n", "        assert 2\n") + (
        "\n\n@pytest.mark.parametrize('n', [1, 2])\ndef test_added(n):\n    assert n\n"
    )
    (tests / "test_mod.py").write_text(new)
    (tmp_path / "source.py").write_text("value = 1\n")
    head = _git_head(tmp_path)
    assert bp.pr_test_nodes(tmp_path, base, head, ["tests/test_mod.py"]) == [
        "tests/test_mod.py::TestBox::test_edited",
        "tests/test_mod.py::test_added",
    ]
    monkeypatch.setattr(
        provision,
        "temporary_exact_head_worktree",
        contextlib.contextmanager(lambda *_a: (yield tmp_path)),
    )
    seen = {}

    def recheck(spec, _worktree, base_ref, **_kw):
        seen["timeout"] = os.environ.get("ORCH_RUNTIME_AC_TIMEOUT")
        seen["spec"] = spec
        return {"result": "PASS"}

    monkeypatch.setattr(runtime_ac_gate, "recheck_merged", recheck)
    monkeypatch.delenv("ORCH_RUNTIME_AC_TIMEOUT", raising=False)
    gate = bp._run_gate("o/r#2", {"target": "o/r#2", "body": "", "base_oid": base}, head, None)
    assert gate["tests_from"] == "pr"
    breaks = [
        c
        for ac in seen["spec"]["acceptance_criteria"]
        for c in ac["checks"]
        if c["type"] == "deliberate_break"
    ]
    assert breaks[0]["test_paths"] == [
        "tests/test_mod.py::TestBox::test_edited",
        "tests/test_mod.py::test_added",
    ]
    assert gate["added_nodes"] == ["tests/test_mod.py::test_added"]
    # the detached break gets the longer budget, and the caller's environment is restored
    assert seen["timeout"] == str(bp.BREAK_TIMEOUT_S)
    assert "ORCH_RUNTIME_AC_TIMEOUT" not in os.environ
    monkeypatch.setenv("ORCH_RUNTIME_AC_TIMEOUT", "45")
    bp._run_gate("o/r#2", {"target": "o/r#2", "body": "", "base_oid": base}, head, None)
    assert seen["timeout"] == "45"  # an explicit setting wins
    # a change to a helper only adds no test function: not applicable, said so
    (tests / "test_mod.py").write_text(new.replace("return 1", "return 1  # same"))
    (tmp_path / "source.py").write_text("value = 2\n")
    helper_only = _git_head(tmp_path)
    gate = bp._run_gate(
        "o/r#3", {"target": "o/r#3", "body": "", "base_oid": head}, helper_only, None
    )
    assert gate == {
        "result": "NOT_APPLICABLE",
        "reason": "the PR adds no Python test function",
    }
