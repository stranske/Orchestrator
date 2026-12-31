"""Production boundary regressions for the retained issue558 acceptance contract."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

import adapters
import adversarial as adv
import feedback
import router

HEAD = "a" * 40
MERGED = "b" * 40


@pytest.fixture
def brain(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize("failing_call", [1, 2])
def test_restore_checks_each_git_return_code(monkeypatch, failing_call):
    calls = []

    def git(*args):
        calls.append(args)
        return subprocess.CompletedProcess(args, int(len(calls) == failing_call), "", "refused")

    monkeypatch.setattr(adv, "_git", git)
    with pytest.raises(RuntimeError, match="restore failed"):
        adv._restore_worktree("/private/review", HEAD)


def test_untracked_reviewer_file_invalidates_the_tree(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "tracked.txt").write_text("base")
    subprocess.run(["git", "-C", str(tmp_path), "add", "tracked.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@e",
            "commit",
            "-qm",
            "base",
        ],
        check=True,
    )
    head = adv._worktree_head(str(tmp_path))
    (tmp_path / "conftest.py").write_text('raise RuntimeError("shadow")')
    assert adv._tree_changed(adv._worktree_state(str(tmp_path)), head)
    with pytest.raises(RuntimeError, match="untracked"):
        adv._restore_worktree(str(tmp_path), head)
    assert (tmp_path / "conftest.py").exists(), "refuse unknown data; never delete it"


def judge(**kwargs):
    return adv.review_at_head(
        "o/r#7",
        HEAD,
        worktree="/private/review",
        head_fn=lambda _: kwargs.get("checkout_head", HEAD),
        **kwargs,
    )


def test_dirty_initial_tree_dispatches_no_reviewer(brain):
    calls = []
    out = judge(
        reviewers=["vibe"],
        state_fn=lambda _: {"head": HEAD, "dirty": "?? shadow"},
        review_fn=lambda *a: calls.append(a),
    )
    assert out["status"] == "failed" and calls == []


def test_restore_failure_records_inconclusive_without_second_reviewer(brain):
    calls = []
    states = iter([{"head": HEAD, "dirty": ""}, {"head": HEAD, "dirty": " M changed"}])

    def review(*a):
        calls.append(a)
        return {"verdict": "PASS"}

    def restore(*a):
        raise RuntimeError("restore refused")

    out = judge(
        reviewers=["auto"],
        choose_fn=lambda _: {"agent": "vibe"},
        state_fn=lambda _: next(states),
        restore_fn=restore,
        review_fn=review,
    )
    assert out["verdict"] == "INCONCLUSIVE" and len(calls) == 1
    assert out["result"]["attempts"][0]["outcome"] == "restore_failed"
    assert out["lineage"]["event_id"]


def test_explicit_author_excluded_and_coverage_inconclusive(brain):
    seats = []

    def review(wt, reviewers, context):
        seats.append(reviewers)
        return {"verdict": "PASS"}

    out = judge(reviewers=["codex", "vibe"], exclude={"codex"}, review_fn=review)
    assert seats == [["vibe"]] and out["verdict"] == "INCONCLUSIVE"


def test_unenforceable_boundary_never_dispatches(monkeypatch):
    monkeypatch.setattr(
        adapters, "write_boundary_unenforceable", lambda _: "nested sandbox unavailable"
    )
    monkeypatch.setattr(
        adv.dispatcher, "offload", lambda *a, **k: pytest.fail("unconfined dispatch")
    )
    out = adv.review("/private/review", ["codex"], "test", veto_threshold=1)
    assert out["verdict"] == "INCONCLUSIVE" and out["by_reviewer"]["codex"]["status"] == "no_seat"


def test_enforced_boundary_protects_live_home_and_sibling(monkeypatch, tmp_path):
    monkeypatch.setattr(adapters, "write_boundary_unenforceable", lambda _: None)
    monkeypatch.setattr(
        adv, "_git", lambda *a: subprocess.CompletedProcess(a, 0, str(tmp_path / "gitdir"), "")
    )
    out = adv._git_write_boundary("vibe", str(tmp_path / "review"))
    assert str(Path.home()) in out["protect"] and str(tmp_path) in out["protect"]
    assert out["allow"] == []


def test_source_closure_retries_without_second_create(brain):
    creates = []
    closes = []

    def gh(cmd):
        verb = cmd[1:3]
        code = 0
        if verb == ["issue", "list"]:
            body = "[]"
        elif verb == ["label", "list"]:
            body = "[]"
        elif verb == ["issue", "create"]:
            creates.append(cmd)
            body = "https://github.com/o/r/issues/90"
        elif verb == ["pr", "view"]:
            body = json.dumps(
                {
                    "state": "MERGED",
                    "closingIssuesReferences": [
                        {"number": 6, "repository": {"owner": {"login": "o"}, "name": "r"}}
                    ],
                }
            )
        elif verb == ["issue", "view"]:
            body = '{"state":"OPEN"}'
        elif verb == ["issue", "close"]:
            closes.append(cmd)
            code = int(len(closes) == 1)
            body = ""
        else:
            raise AssertionError(cmd)
        return subprocess.CompletedProcess(cmd, code, body, "failed" if code else "")

    outcome = {
        "verdict": "BLOCKED",
        "key": "closure-retry",
        "reviewers": ["vibe"],
        "result": {"blockers": []},
    }
    first = adv.file_followup("o/r#7", HEAD, outcome, gh=gh)
    assert first.get("closure_complete") is False
    second = adv.file_followup("o/r#7", HEAD, outcome, gh=gh)
    assert second.get("closure_complete") is True and len(creates) == 1 and len(closes) == 2


def test_label_list_failure_does_not_prevent_pending_receipt(brain):
    def gh(cmd):
        verb = cmd[1:3]
        if verb == ["issue", "list"]:
            return subprocess.CompletedProcess(cmd, 0, "[]", "")
        if verb == ["label", "list"]:
            return subprocess.CompletedProcess(cmd, 1, "not JSON", "denied")
        if verb == ["issue", "create"]:
            return subprocess.CompletedProcess(cmd, 1, "", "lost")
        raise AssertionError(cmd)

    out = adv.file_followup("o/r#7", HEAD, {"verdict": "BLOCKED", "key": "label-failure"}, gh=gh)
    assert out["filed"] is False
    assert (
        json.loads(adv._followup_record_path("label-failure").read_text())["state"]
        == "create_pending"
    )


def test_merged_checkout_keeps_original_pr_memo_key(brain):
    out = judge(checkout_head=MERGED, reviewers=["vibe"], review_fn=lambda *a: {"verdict": "PASS"})
    assert out["head"] == HEAD and out["result"]["evaluated_head"] == MERGED
    assert adv.recorded_verdict("o/r#7", HEAD, ["vibe"])["state"] == "found"


def test_detached_spawn_binds_actual_merge_and_original_head(brain):
    calls = []

    class Process:
        pid = 1

    out = adv.spawn_post_merge_panel(
        "o/r#7",
        HEAD,
        "context",
        {"codex"},
        merge_head_fn=lambda _: MERGED,
        popen=lambda cmd, **k: calls.append(cmd) or Process(),
    )
    assert out["status"] == "scheduled_after_merge"
    assert calls[0][calls[0].index("--head") + 1] == HEAD
    assert calls[0][calls[0].index("--checkout-head") + 1] == MERGED


def test_boundary_protects_configured_state_and_database(monkeypatch, tmp_path):
    monkeypatch.setattr(adapters, "write_boundary_unenforceable", lambda _: None)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "external-state"))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "external-brain" / "feedback.db")
    monkeypatch.setattr(
        adv, "_git", lambda *a: subprocess.CompletedProcess(a, 0, str(tmp_path / "gitdir"), "")
    )
    out = adv._git_write_boundary("vibe", str(tmp_path / "review"))
    assert str(tmp_path / "external-state") in out["protect"]
    assert str(tmp_path / "external-brain") in out["protect"]


def test_boundary_refuses_a_cwd_that_regrants_live_state(monkeypatch, tmp_path):
    monkeypatch.setattr(adapters, "write_boundary_unenforceable", lambda _: None)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "review" / "live-state"))
    monkeypatch.setattr(
        adv, "_git", lambda *a: subprocess.CompletedProcess(a, 0, str(tmp_path / "gitdir"), "")
    )
    assert adv._git_write_boundary("vibe", str(tmp_path / "review")) is None


def _make_clone(tmp_path: Path) -> Path:
    origin = tmp_path / "origin"
    clone = tmp_path / "clone"
    subprocess.run(["git", "init", "-q", str(origin)], check=True)
    (origin / "tracked.txt").write_text("base\n")
    subprocess.run(["git", "-C", str(origin), "add", "tracked.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(origin),
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@e",
            "commit",
            "-qm",
            "base",
        ],
        check=True,
    )
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    return clone


def test_an_ordinary_clone_can_be_reviewed(tmp_path, monkeypatch):
    clone = _make_clone(tmp_path)

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain" / "feedback.db")
    monkeypatch.delenv("CODEX_SANDBOX", raising=False)
    monkeypatch.delenv("ORCH_CODEX_BYPASS_INNER_SANDBOX", raising=False)
    if not Path(adapters.SANDBOX_EXEC).exists():
        fake_sandbox = tmp_path / "sandbox-exec"
        fake_sandbox.write_text("")
        monkeypatch.setattr(adapters, "SANDBOX_EXEC", str(fake_sandbox))

    reviewers = [
        entry["agent"]
        for entry in router.ROUTE_TABLE[adv.REVIEW_TASK_TYPE]["agents"]
        if entry["agent"] not in router.BACKUP_AGENTS
        and adapters.write_boundary_unenforceable(entry["agent"]) is None
    ]
    assert {"codex", "claude", "gemini", "cursor", "vibe"}.issubset(reviewers)

    git_dir = (clone / ".git").resolve()
    for agent in reviewers:
        boundary = adv._git_write_boundary(agent, str(clone))
        assert boundary is not None, agent
        assert str(git_dir) in boundary["protect"], agent
        protect, allow = adapters.write_boundary_roots(
            boundary["protect"], boundary["allow"], clone, agent=agent
        )
        assert str(git_dir) in protect, agent
        # Claude alone gets one folder more: its own session record of this checkout.
        record = [str(adapters._claude_project_dir(clone))] if agent == "claude" else []
        assert allow == [str(clone.resolve()), *record], agent
        wrapped = adapters.apply_write_boundary(agent, ["true"], protect, allow)
        if agent != "codex":
            assert wrapped[0] == adapters.SANDBOX_EXEC and wrapped[1] == "-p", agent
            assert "\\.git(/|$)" in wrapped[2], agent

    nested = clone / "nested-secret"
    nested.mkdir()
    nested_git = clone / "sub" / ".git"
    nested_git.mkdir(parents=True)
    with pytest.raises(adapters.WorkspaceRefused, match="lies under writable grant"):
        adapters.write_boundary_roots([nested], [], clone, agent="gemini")
    with pytest.raises(adapters.WorkspaceRefused, match="lies under writable grant"):
        adapters.write_boundary_roots([nested_git], [], clone, agent="gemini")
    with pytest.raises(adapters.WorkspaceRefused, match="lies under writable grant"):
        adapters.write_boundary_roots([git_dir / "config"], [], clone, agent="gemini")
    with pytest.raises(adapters.WorkspaceRefused, match="lies under writable grant"):
        adapters.write_boundary_roots([git_dir], [], clone, agent="muse")
    with monkeypatch.context() as mp:
        mp.setenv("ORCH_CODEX_BYPASS_INNER_SANDBOX", "1")
        with pytest.raises(adapters.WorkspaceRefused, match="lies under writable grant"):
            adapters.write_boundary_roots([git_dir], [], clone, agent="codex")
    with monkeypatch.context() as mp:
        mp.setattr(adapters, "SANDBOX_EXEC", str(tmp_path / "missing-sandbox-exec"))
        with pytest.raises(adapters.WorkspaceRefused, match="lies under writable grant"):
            adapters.write_boundary_roots([git_dir], [], clone, agent="gemini")


def test_the_git_folder_of_a_clone_stays_closed(tmp_path, monkeypatch):
    if sys.platform != "darwin" or not Path(adapters.SANDBOX_EXEC).is_file():
        pytest.skip(f"requires macOS sandbox tool {adapters.SANDBOX_EXEC}")

    clone = _make_clone(tmp_path)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain" / "feedback.db")
    monkeypatch.delenv("CODEX_SANDBOX", raising=False)

    boundary = adv._git_write_boundary("gemini", str(clone))
    assert boundary is not None
    protect, allow = adapters.write_boundary_roots(
        boundary["protect"], boundary["allow"], clone, agent="gemini"
    )
    profile = adapters.seatbelt_write_profile(protect, allow)

    git_config = clone.resolve() / ".git" / "config"
    assert git_config.is_file()
    original_config = git_config.read_text(encoding="utf-8")
    beside = clone.resolve() / "allowed-beside.txt"

    probe = (
        "import pathlib, sys\n"
        "git_config, beside = map(pathlib.Path, sys.argv[1:3])\n"
        "try:\n"
        "    with git_config.open('a', encoding='utf-8') as fh:\n"
        "        fh.write('# tampered\\n')\n"
        "except PermissionError:\n"
        "    pass\n"
        "else:\n"
        "    raise AssertionError('write to .git/config was allowed')\n"
        "beside.write_text('allowed\\n', encoding='utf-8')\n"
    )
    proc = subprocess.run(
        [
            adapters.SANDBOX_EXEC,
            "-p",
            profile,
            sys.executable,
            "-I",
            "-c",
            probe,
            str(git_config),
            str(beside),
        ],
        cwd=str(clone.resolve()),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert git_config.read_text(encoding="utf-8") == original_config
    assert beside.read_text(encoding="utf-8") == "allowed\n"


def test_a_refusal_is_named_in_the_result(brain, monkeypatch):
    refusal_error = (
        "refusing gemini: protected path /private/review/.git lies under writable grant "
        "/private/review"
    )
    monkeypatch.setattr(
        adv,
        "_git_write_boundary",
        lambda agent, worktree: {"protect": [f"{worktree}/.git"], "allow": []},
    )
    monkeypatch.setattr(
        adv.dispatcher,
        "offload",
        lambda *a, **k: {
            "agent": "gemini",
            "exit": 2,
            "output": "",
            "error": refusal_error,
            "run_id": None,
        },
    )

    out = adv.review("/private/review", ["gemini"], "test context", veto_threshold=1)
    assert out["verdict"] == "INCONCLUSIVE"
    assert out["by_reviewer"]["gemini"] == {
        "status": "refused",
        "reason": f"reviewer refused: {refusal_error}",
    }
    assert f"reviewer refused: {refusal_error}" in out["inconclusive_reason"]

    auto_out = judge(
        reviewers=["auto"],
        choose_fn=lambda excluded: (
            {"agent": "gemini"} if "gemini" not in excluded else {"agent": None, "reason": "none"}
        ),
    )
    assert auto_out["verdict"] == "INCONCLUSIVE"
    assert auto_out["result"]["attempts"][0] == {
        "agent": "gemini",
        "outcome": "refused",
        "reason": f"reviewer refused: {refusal_error}",
    }
    assert f"reviewer refused: {refusal_error}" in auto_out["result"]["inconclusive_reason"]

    monkeypatch.setattr(
        adv.dispatcher,
        "offload",
        lambda *a, **k: {
            "agent": "codex",
            "exit": 2,
            "output": "",
            "refused": "capacity_shed",
            "error": "codex is shed",
            "run_id": None,
        },
    )
    shed = adv.review("/private/review", ["codex"], "test context", veto_threshold=1)
    assert shed["verdict"] == "INCONCLUSIVE"
    assert shed["by_reviewer"]["codex"] == {
        "status": "refused",
        "reason": "reviewer refused: codex is shed",
    }
    assert "reviewer refused: codex is shed" in shed["inconclusive_reason"]

    monkeypatch.setattr(
        adv.dispatcher,
        "offload",
        lambda *a, **k: {
            "agent": "gemini",
            "exit": None,
            "output": "",
            "disabled": True,
            "run_id": None,
        },
    )
    disabled = adv.review("/private/review", ["gemini"], "test context", veto_threshold=1)
    assert disabled["verdict"] == "INCONCLUSIVE"
    assert disabled["by_reviewer"]["gemini"] == {
        "status": "refused",
        "reason": "reviewer refused: offload disabled",
    }
    assert "reviewer refused: offload disabled" in disabled["inconclusive_reason"]

    monkeypatch.setattr(
        adv.dispatcher,
        "offload",
        lambda *a, **k: {
            "agent": "gemini",
            "exit": 0,
            "output": "no json here",
            "run_id": "offload-1",
        },
    )
    missing = adv.review("/private/review", ["gemini"], "test context", veto_threshold=1)
    assert missing["verdict"] == "INCONCLUSIVE"
    assert missing["by_reviewer"]["gemini"] is None
    assert "reviewer refused:" not in missing["inconclusive_reason"]
