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
    with_source = bp.repair_block(
        {"target": "o/r#1", "pr": 5, "paths": ["src/a.py"]}, spawn_fn=noop
    )
    assert with_source and "`tests/t.py::test_y`" in with_source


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


def test_an_issue_with_no_break_obligation_breaks_the_prs_own_changed_tests(tmp_path, monkeypatch):
    """First live day (2026-12-13): 70 of 113 runs were unrunnable because the issue named no break
    obligation, while 44 of those 47 PRs changed both source and Python tests. The gate now
    measures the PR's own changed tests there; issue-named nodes still take precedence."""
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
    gate = bp._run_gate("o/r#2", no_obligation, head, head)
    assert gate["tests_from"] == "pr" and seen["base"] == head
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
    gate = bp._run_gate("o/r#2", {"target": "o/r#1", "body": "", "base_oid": base}, head, head)
    assert gate["tests_from"] == "pr"
    # issue-named break obligation wins over the PR's files
    named = {
        "target": "o/r#1",
        "body": "## Acceptance Criteria\n- break `tests/test_new.py::test_x` and revert",
        "base_oid": base,
    }
    assert bp._run_gate("o/r#2", named, head, head)["tests_from"] == "issue"
    # no obligation and no changed test file: unrunnable
    (tmp_path / "source.py").write_text("value = 2\n")
    source_only = _git_head(tmp_path)
    bare = {"target": "o/r#1", "body": "", "base_oid": head}
    assert bp._run_gate("o/r#2", bare, source_only, head)["result"] == "UNRUNNABLE"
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
    nodes hollow, nearly all tests that predate the PR. Only added or changed test functions count.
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
    # the detached break gets the longer budget, and the caller's environment is restored
    assert seen["timeout"] == str(bp.BREAK_TIMEOUT_S)
    assert "ORCH_RUNTIME_AC_TIMEOUT" not in os.environ
    monkeypatch.setenv("ORCH_RUNTIME_AC_TIMEOUT", "45")
    bp._run_gate("o/r#2", {"target": "o/r#2", "body": "", "base_oid": base}, head, None)
    assert seen["timeout"] == "45"  # an explicit setting wins
    # a change to a helper only names no test function: unrunnable, said so
    (tests / "test_mod.py").write_text(new.replace("return 1", "return 1  # same"))
    (tmp_path / "source.py").write_text("value = 2\n")
    helper_only = _git_head(tmp_path)
    gate = bp._run_gate(
        "o/r#3", {"target": "o/r#3", "body": "", "base_oid": head}, helper_only, None
    )
    assert gate == {
        "result": "UNRUNNABLE",
        "reason": "the PR's test files change no test function",
    }
