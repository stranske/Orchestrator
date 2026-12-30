"""A shadow spec with no executable check gets the PR's own tests as a deliberate break.

ORCH-ANCHOR: shadow-derived-break (owner decision 2026-12-17, "Consumer + derive checks").
Measured 2026-12-17: of 62 PRs whose shadow spec held no executable check after the #1871 deploy,
52 changed test files and 32 changed tests and Python source; issue-derived specs carry a deliberate
break only when the issue text says "break ... revert".
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import contextmanager

import pytest

import capabilities
import feedback
import keepalive_outcomes
import provision
import runtime_ac
import runtime_ac_gate as gate


@pytest.fixture(autouse=True)
def _runtime_ac_restored(monkeypatch):
    """These tests cover the check as it runs when restored; its retirement (2026-12-30) has its own
    file, test_runtime_ac_checks_retired.py."""
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, "runtime-ac-checks", raising=False)


MANUAL_BODY = """## Tasks
- [ ] Do the thing.
## Acceptance Criteria
- Verify the dashboard shows the new column.
"""

BASE_SOURCE = "def double(x):\n    return x\n"
HEAD_SOURCE = "def double(x):\n    return 2 * x\n"
BASE_TEST = "import m\n\n\ndef test_old():\n    assert m.double(0) == 0\n"
# The PR adds one test that discriminates (fails against the base) ...
STRONG_TEST = BASE_TEST + "\n\ndef test_new():\n    assert m.double(3) == 6\n"
# ... or one that passes against the base too (hollow).
HOLLOW_TEST = BASE_TEST + "\n\ndef test_new():\n    assert m.double(0) == 0\n"


@pytest.fixture
def private_brain(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(gate, "_worktree_interpreter", lambda _worktree, **_k: sys.executable)
    monkeypatch.delenv("ORCH_RUNTIME_AC_ALLOW_COMMANDS", raising=False)
    monkeypatch.delenv(runtime_ac.PYTEST_NODE_FLAG, raising=False)
    monkeypatch.delenv(gate.SHADOW_DERIVED_BREAK_FLAG, raising=False)
    with feedback._conn():
        pass
    return tmp_path


def _git_env():
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        env.pop(key, None)
    return env


def _git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
        text=True,
        env=_git_env(),
    ).stdout.strip()


def _commit(path, files, message):
    for rel, text in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            target.unlink()
        else:
            target.write_text(text, encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", message)
    return _git(path, "rev-parse", "HEAD")


def _pr_repo(path, head_files):
    """A repository whose origin/main is the base, and whose HEAD is the PR head."""
    path.mkdir()
    _git(path, "init", "-q")
    base = _commit(
        path,
        {"m.py": BASE_SOURCE, "tests/test_m.py": BASE_TEST, "conftest.py": ""},
        "base",
    )
    _git(path, "update-ref", "refs/remotes/origin/main", base)
    head = _commit(path, head_files, "pr")
    return base, head


def _manual_spec(spec_dir, target):
    spec = runtime_ac.author_issue_spec("owner/repo#9", MANUAL_BODY, target=target)
    path = gate.spec_path(target, spec_dir=spec_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(spec), encoding="utf-8")
    return spec


# --- what can be derived ------------------------------------------------------------------------


def test_the_derived_break_names_only_the_test_functions_the_pr_changed(tmp_path):
    base, head = _pr_repo(tmp_path / "r", {"m.py": HEAD_SOURCE, "tests/test_m.py": STRONG_TEST})
    spec = runtime_ac.author_issue_spec("o/r#9", MANUAL_BODY, target="o/r#10")
    derived, why = gate.derive_pr_break(spec, tmp_path / "r", head)
    assert why is None
    added = derived["acceptance_criteria"][-1]
    (check,) = added["checks"]
    assert check["type"] == "deliberate_break"
    assert check["derived_from"] == gate.SHADOW_DERIVED_FROM
    # Measured against the merge base, never origin/main's moving tip.
    assert check["base_ref"] == base
    # The PR's own test function, not the file's older tests.
    assert check["test_cmd"].endswith("tests/test_m.py::test_new")
    assert "test_old" not in check["test_cmd"]
    assert check["id"] == f"AC{len(spec['acceptance_criteria']) + 1}-BREAK"
    # The once-authored spec is untouched; the derived copy validates.
    assert len(spec["acceptance_criteria"]) == len(derived["acceptance_criteria"]) - 1
    assert runtime_ac.validate_spec(derived) == []
    assert gate.shadow_spec_executable(derived, allow_command_checks=False)


@pytest.mark.parametrize(
    "head_files, why",
    [
        ({"tests/test_m.py": STRONG_TEST}, "the PR changes no source file"),
        ({"m.py": HEAD_SOURCE, "tests/test_m.py": None}, "the PR changes no Python test file"),
        (
            {"m.py": HEAD_SOURCE, "tests/test_m.py": "# a comment\n" + BASE_TEST},
            "the PR's test files change no test function",
        ),
    ],
)
def test_nothing_is_derived_without_changed_source_and_test_functions(tmp_path, head_files, why):
    _base, head = _pr_repo(tmp_path / "r", head_files)
    spec = runtime_ac.author_issue_spec("o/r#9", MANUAL_BODY, target="o/r#10")
    derived, reason = gate.derive_pr_break(spec, tmp_path / "r", head)
    assert derived is None
    assert reason.startswith(why)


def test_a_slot_is_spent_only_on_a_pr_that_changes_tests_and_source():
    both = ["src/m.py", "tests/test_m.py"]
    assert gate.shadow_derived_slot("o/r#1", "h", files=both, executed_heads={}) is None
    # An unread file list keeps the old answer: no slot, no derivation.
    assert (
        gate.shadow_derived_slot("o/r#1", "h", files=None, executed_heads={})
        == gate.SHADOW_NO_EXECUTABLE_CHECK
    )
    for files in (["tests/test_m.py"], ["src/m.py"], ["docs/x.md", "tests/test_m.py"]):
        assert (
            gate.shadow_derived_slot("o/r#1", "h", files=files, executed_heads={})
            == gate.SHADOW_NO_EXECUTABLE_CHECK
        )
    assert (
        gate.shadow_derived_slot("O/R#1", "h", files=both, executed_heads={("o/r#1", "h"): []})
        == gate.SHADOW_HEAD_ALREADY_EXECUTED
    )
    # An unread executed-heads index spends the slot (fail toward motion).
    assert gate.shadow_derived_slot("o/r#1", "h", files=both, executed_heads=None) is None


def test_the_kill_switch():
    assert gate.derived_break_enabled({})
    assert gate.derived_break_enabled({gate.SHADOW_DERIVED_BREAK_FLAG: "1"})
    assert not gate.derived_break_enabled({gate.SHADOW_DERIVED_BREAK_FLAG: "0"})
    assert not gate.derived_break_enabled({gate.SHADOW_DERIVED_BREAK_FLAG: "off"})


@pytest.mark.parametrize("reason", ["SHADOW_NO_DERIVABLE_CHECK", "SHADOW_HEAD_ALREADY_ON_MAIN"])
def test_a_head_that_can_give_no_other_answer_is_indexed_like_an_executed_one(reason):
    row = {
        "shadow_only": True,
        "gate_status": "planned",
        "target": "O/R#3",
        "observed_head_sha": "h",
        "created_ts": 5,
        "terminal_reason": getattr(gate, reason),
    }
    assert gate.shadow_executed_heads(events=[row]) == {("o/r#3", "h"): []}
    # Any other planned row (budget, no executable check) is not an execution.
    other = dict(row, terminal_reason=gate.SHADOW_NO_EXECUTABLE_CHECK)
    assert gate.shadow_executed_heads(events=[other]) == {}


# --- the observation runs it, end to end ---------------------------------------------------------


@pytest.mark.parametrize(
    "test_text, break_verdict",
    [(STRONG_TEST, "PASS"), (HOLLOW_TEST, "FAIL_HOLLOW")],
)
def test_the_observation_runs_the_derived_break_and_marks_its_evidence(
    private_brain, test_text, break_verdict
):
    checkout = private_brain / "checkout"
    _base, head = _pr_repo(checkout, {"m.py": HEAD_SOURCE, "tests/test_m.py": test_text})
    target = "owner/repo#10"
    authored = _manual_spec(private_brain / "specs", target)
    result = gate.observe_shadow_spec(
        target,
        "fixture",
        spec_dir=private_brain / "specs",
        env={"ORCH_RUN_RUNTIME_AC": "1"},
        worktree=str(checkout),
        head_sha=head,
        derive_break=True,
    )
    assert result["status"] == "executed", result
    expected_id = f"AC{len(authored['acceptance_criteria']) + 1}-BREAK"
    assert result["derived_check_ids"] == [expected_id]
    (event,) = [r for r in feedback.runtime_ac_gate_events() if r["gate_status"] == "executed"]
    (row,) = [r for r in event["audit_evidence"] if r["type"] == "deliberate_break"]
    assert row["id"] == expected_id
    assert row["derived_from"] == gate.SHADOW_DERIVED_FROM
    assert row["status"] == ("PASS" if break_verdict == "PASS" else "FAIL")
    if break_verdict == "FAIL_HOLLOW":
        assert row["reason"].startswith("candidate tests still pass against the base")
    # The spec file on disk is the once-authored one.
    on_disk = json.loads(gate.spec_path(target, spec_dir=private_brain / "specs").read_text())
    assert on_disk["acceptance_criteria"] == authored["acceptance_criteria"]


@pytest.mark.parametrize("merge", ["open", "squash", "merge-commit"])
def test_an_authored_break_is_measured_against_the_pre_change_code_after_the_merge(
    private_brain, merge, monkeypatch
):
    """The authored spec says origin/main, which holds the change once the PR has merged: a strong
    test then passes on both sides and read hollow (at least 6 of 11 such PRs on 2026-12-22)."""
    checkout = private_brain / "checkout"
    base, head = _pr_repo(checkout, {"m.py": HEAD_SOURCE, "tests/test_m.py": STRONG_TEST})
    target = "owner/repo#12"
    spec, _why = gate.derive_pr_break(_manual_spec(private_brain / "specs", target), checkout, head)
    (check,) = spec["acceptance_criteria"][-1]["checks"]
    del check["derived_from"]
    check["base_ref"] = "origin/main"
    gate.spec_path(target, spec_dir=private_brain / "specs").write_text(json.dumps(spec))
    if merge == "squash":
        # Main then moves on: with an identical tree the runner answers NOT_APPLICABLE, and with any
        # other source change it reads the strong test as hollow.
        _git(checkout, "checkout", "-q", "-b", "main", base)
        _git(checkout, "merge", "-q", "--squash", head)
        _git(checkout, "commit", "-qm", "squash")
        tip = _commit(checkout, {"other.py": "X = 1\n"}, "someone else's merge")
        _git(checkout, "update-ref", "refs/remotes/origin/main", tip)
        _git(checkout, "checkout", "-q", head)
    elif merge == "merge-commit":  # the head is on main itself: no pre-change code can be named
        _git(checkout, "update-ref", "refs/remotes/origin/main", head)
        monkeypatch.setattr(
            gate, "_worktree_interpreter", lambda *_a, **_k: pytest.fail("must not provision")
        )
        monkeypatch.setattr(
            runtime_ac, "run_verification", lambda *_a, **_k: pytest.fail("must not run checks")
        )
    result = gate.observe_shadow_spec(
        target,
        "fixture",
        spec_dir=private_brain / "specs",
        env={"ORCH_RUN_RUNTIME_AC": "1"},
        worktree=str(checkout),
        head_sha=head,
    )
    (event,) = feedback.runtime_ac_gate_events()
    if merge == "merge-commit":
        assert result["status"] == "planned" and event["gate_status"] == "planned"
        assert event["terminal_reason"] == gate.SHADOW_HEAD_ALREADY_ON_MAIN
        assert result["reason"] == gate.SHADOW_HEAD_ALREADY_ON_MAIN
        assert "environment_error" not in result
        return
    assert result["status"] == "executed", result
    (row,) = [r for r in event["audit_evidence"] if r["type"] == "deliberate_break"]
    assert row["status"] == "PASS", row


def test_an_observation_with_nothing_to_derive_runs_nothing_and_records_why(
    private_brain, monkeypatch
):
    checkout = private_brain / "checkout"
    _base, head = _pr_repo(checkout, {"tests/test_m.py": STRONG_TEST})
    target = "owner/repo#11"
    _manual_spec(private_brain / "specs", target)
    monkeypatch.setattr(
        runtime_ac, "run_verification", lambda *_a, **_k: pytest.fail("nothing should run")
    )
    result = gate.observe_shadow_spec(
        target,
        "fixture",
        spec_dir=private_brain / "specs",
        env={"ORCH_RUN_RUNTIME_AC": "1"},
        worktree=str(checkout),
        head_sha=head,
        derive_break=True,
    )
    assert result["status"] == "planned"
    assert result["reason"] == gate.SHADOW_NO_DERIVABLE_CHECK
    assert result["derivation"] == "the PR changes no source file"
    (event,) = feedback.runtime_ac_gate_events()
    assert event["terminal_reason"] == gate.SHADOW_NO_DERIVABLE_CHECK
    assert (target.lower(), head) in gate.shadow_executed_heads()


# --- the ingest spends a slot on it, once per head -----------------------------------------------


def _pr(number, head):
    return {
        "number": number,
        "state": "OPEN",
        "title": "Delivery",
        "body": f"Closes #{number}",
        "headRefName": f"codex/issue-{number}",
        "headRefOid": head,
        "labels": [{"name": "agent:codex"}],
        "author": {"login": "stranske"},
        "createdAt": "2026-12-15T10:00:00Z",
        "updatedAt": "2026-12-15T10:00:00Z",
    }


def test_ingest_spends_a_slot_deriving_a_break_once_per_head(private_brain, monkeypatch):
    checkout = private_brain / "checkout"
    _base, head = _pr_repo(checkout, {"m.py": HEAD_SOURCE, "tests/test_m.py": STRONG_TEST})
    calls, file_reads = [], []

    @contextmanager
    def provider(target, requested_head):
        calls.append(target)
        yield str(checkout)

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", provider, raising=False)
    monkeypatch.setattr(keepalive_outcomes, "_gh_throttle", lambda _: None)
    monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")
    monkeypatch.setenv(gate.SHADOW_BUDGET_FLAG, "5")
    files = {30: ["m.py", "tests/test_m.py"], 31: ["tests/test_m.py"]}

    def read_files(_repo, number):
        file_reads.append(number)
        return files.get(number)

    kwargs = {
        "_pr_fetch_fn": lambda *_: [_pr(n, head) for n in (30, 31, 32)],
        "_issue_fetch_fn": lambda *_: MANUAL_BODY,
        "_spec_dir": private_brain / "specs",
        "_pr_files_fn": read_files,
    }
    first = keepalive_outcomes.ingest_keepalive_outcomes(["owner/repo"], **kwargs)
    # #30 changes tests and source; #31 only tests; #32's file list was not answered.
    assert calls == ["owner/repo#30"]
    assert first["runtime_ac_shadow_slots"] == {
        "limit": 5,
        "used": 1,
        "refused_for_budget": 0,
        "head_already_executed": 0,
        "no_executable_check": 2,
        "derived": 1,
        "derive_files_unread": 1,
    }
    (executed,) = [r for r in feedback.runtime_ac_gate_events() if r["gate_status"] == "executed"]
    # The issue's manual criterion stays unmeasured (NEEDS_REVIEW); the derived break passed.
    assert executed["target"] == "owner/repo#30"
    assert executed["verifier_verdict"] == "NEEDS_REVIEW"
    (row,) = [r for r in executed["audit_evidence"] if r.get("derived_from")]
    assert row["status"] == "PASS"

    second = keepalive_outcomes.ingest_keepalive_outcomes(["owner/repo"], **kwargs)
    assert calls == ["owner/repo#30"]  # the same head takes no slot again
    assert second["runtime_ac_shadow_slots"]["head_already_executed"] == 1
    assert second["runtime_ac_shadow_slots"]["derived"] == 0
    assert second["runtime_ac_shadow_slots"]["used"] == 0

    # Kill switch: no file read, no slot, the old no-executable-check record.
    monkeypatch.setenv(gate.SHADOW_DERIVED_BREAK_FLAG, "0")
    reads_before = len(file_reads)
    third = keepalive_outcomes.ingest_keepalive_outcomes(["owner/repo"], **kwargs)
    assert len(file_reads) == reads_before
    assert third["runtime_ac_shadow_slots"]["no_executable_check"] == 3
    assert third["runtime_ac_shadow_slots"]["derived"] == 0
