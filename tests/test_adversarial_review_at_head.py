"""The adversarial panel judges each (PR, head SHA) once, and a moved head is never shown an old
verdict.

THE DEFECT (measured 2026-10-05). The panel's only automatic caller was the tick's pre-delegation
hook, which ran on every hourly tick for every high-stakes closer item and keyed nothing: the same
head would have been reviewed again each hour, and the Brain event it recorded did not say which
head it had judged. `adversarial.review_at_head` is now the one entry, keyed on a hash over
(target, head, reviewer set) and recorded in the Brain's completion events.

These tests drive the real recorder and lookup against a disposable Brain; only the reviewers, the
worktree and its head are stubbed.
"""

from __future__ import annotations

import importlib.util
import json
import multiprocessing
import os
import subprocess
import sys
from pathlib import Path

import pytest

import adversarial
import feedback
import paths

TARGET = "o/r#7"
REVIEWERS = ["vibe", "gemini"]


@pytest.fixture
def brain(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    return tmp_path


class Panel:
    """Stub reviewers: counts every real judgment and returns the verdict it is set to."""

    def __init__(self, verdict: str = "BLOCKED") -> None:
        self.verdict = verdict
        self.calls: list[str] = []

    def __call__(self, worktree, reviewers, context):
        self.calls.append(worktree)
        blockers = [{"severity": "high", "finding": "policy fails open", "confidence": 0.9}]
        return {"verdict": self.verdict, "blockers": blockers if self.verdict == "BLOCKED" else []}


def _judge(panel: Panel, head: str, **kwargs):
    return adversarial.review_at_head(
        TARGET,
        head,
        reviewers=REVIEWERS,
        worktree=f"/wt/{head[:6]}",
        head_fn=lambda worktree: head,
        review_fn=panel,
        **kwargs,
    )


def test_the_same_head_is_judged_once_and_its_findings_come_back(brain):
    panel = Panel("BLOCKED")
    first = _judge(panel, "a" * 40)
    assert (first["status"], first["memo"], first["verdict"]) == ("executed", "none", "BLOCKED")
    assert first["inconclusive_at_head"] == 0, first  # a count, so zero is printed as zero
    again = _judge(panel, "a" * 40)
    assert (again["status"], again["memo"], again["verdict"]) == ("reused", "found", "BLOCKED")
    assert again["result"]["blockers"][0]["finding"] == "policy fails open", again
    assert len(panel.calls) == 1, panel.calls


def test_a_moved_head_is_judged_afresh_and_never_shown_the_old_verdict(brain):
    panel = Panel("BLOCKED")
    _judge(panel, "a" * 40)
    panel.verdict = "PASS"
    moved = _judge(panel, "b" * 40)
    assert (moved["status"], moved["verdict"]) == ("executed", "PASS"), moved
    assert len(panel.calls) == 2, panel.calls
    assert adversarial.recorded_verdict(TARGET, "a" * 40, REVIEWERS)["verdict"] == "BLOCKED"
    assert adversarial.recorded_verdict(TARGET, "b" * 40, REVIEWERS)["verdict"] == "PASS"


def test_another_reviewer_set_is_another_judgment(brain):
    panel = Panel("PASS")
    _judge(panel, "a" * 40)
    assert adversarial.recorded_verdict(TARGET, "a" * 40, ["codex"])["state"] == "none"


@pytest.mark.parametrize("from_env", [False, True])
@pytest.mark.parametrize("exclude", [{"codex"}, {"codex", "gemini", "vibe"}])
@pytest.mark.parametrize("blocker", [False, True])
def test_explicit_author_exclusion_preserves_required_coverage(
    brain, monkeypatch, from_env, exclude, blocker
):
    """Drive the production reviewer/aggregate path; only the provider call is faked."""
    invoked = []
    head = "a" * 40
    requested = ["codex", "gemini", "vibe"]

    def offload(agent, *args, **kwargs):
        invoked.append(agent)
        return {"output": json.dumps({"blocker": blocker, "severity": "high"})}

    monkeypatch.setattr(adversarial, "_capability_heartbeat", lambda: None)
    monkeypatch.setattr(adversarial, "_git_write_boundary", lambda *a: {"protect": [], "allow": []})
    monkeypatch.setattr(adversarial.dispatcher, "offload", offload)
    kwargs = (
        {"env": {"ORCH_ADVERSARIAL_REVIEWERS": ",".join(requested)}}
        if from_env
        else {"reviewers": requested}
    )
    out = adversarial.review_at_head(
        TARGET, head, worktree="/private/review", head_fn=lambda _: head, exclude=exclude, **kwargs
    )
    assert invoked == [r for r in requested if r not in exclude]
    assert out["verdict"] == "INCONCLUSIVE" and out["conclusive"] is False
    result = out["result"]
    assert result["veto_threshold"] == 2
    assert result["reviewers_requested"] == len(requested)
    assert result["n_reviewers"] == len(invoked)
    assert result["reviewers_missing"] == len(requested) - len(invoked)
    assert result["n_vetoes"] == (len(invoked) if blocker else 0)
    assert len(result["blockers"]) == result["n_vetoes"]
    memo = adversarial.recorded_verdict(TARGET, head, out["reviewers"])
    assert memo["state"] == "none" and memo["inconclusive_at_head"] == 1


def test_explicit_author_exclusion_cannot_reuse_a_smaller_panel_pass(brain):
    head = "a" * 40
    requested = ["codex", "gemini", "vibe"]
    seats = []

    def review(worktree, reviewers, context):
        seats.append(list(reviewers))
        return adversarial.aggregate_veto(
            [{"blocker": False, "severity": "none"} for _ in reviewers],
            veto_threshold=2,
            reviewers_requested=len(reviewers),
        )

    # A valid pass for two reviewers cannot qualify a request for three after author exclusion.
    first = adversarial.review_at_head(
        TARGET,
        head,
        reviewers=requested[1:],
        worktree="/private/review",
        head_fn=lambda _: head,
        review_fn=review,
    )
    assert first["verdict"] == "PASS"
    for _ in range(2):
        out = adversarial.review_at_head(
            TARGET,
            head,
            reviewers=requested,
            exclude={"codex"},
            worktree="/private/review",
            head_fn=lambda _: head,
            review_fn=review,
        )
        assert out["status"] == "executed" and out["verdict"] == "INCONCLUSIVE"
        assert out["result"]["reviewers_requested"] == 3
        assert out["result"]["n_reviewers"] == 2
    assert seats == [["gemini", "vibe"]] * 3


def test_automatic_selection_never_offers_or_dispatches_the_author(brain, monkeypatch):
    import router

    head = "a" * 40
    offered = []
    invoked = []

    def select(task_type, cap, *, only, learned):
        offered.append(only)
        assert "codex" not in only
        return {"agent": "gemini"}

    def offload(agent, *args, **kwargs):
        invoked.append(agent)
        return {"output": '{"blocker": false, "severity": "none"}'}

    monkeypatch.setattr(router, "load_capacity", lambda: {})
    monkeypatch.setattr(router, "learned_ranks", lambda: {})
    monkeypatch.setattr(router, "select_agent", select)
    monkeypatch.setattr(adversarial, "_capability_heartbeat", lambda: None)
    monkeypatch.setattr(adversarial, "_git_write_boundary", lambda *a: {"protect": [], "allow": []})
    monkeypatch.setattr(adversarial.dispatcher, "offload", offload)
    out = adversarial.review_at_head(
        TARGET,
        head,
        reviewers=["auto"],
        exclude={"codex"},
        worktree="/private/review",
        head_fn=lambda _: head,
    )
    assert offered and invoked == ["gemini"]
    assert out["verdict"] == "PASS" and out["result"]["veto_threshold"] == 1


def test_an_inconclusive_panel_is_re_run_at_the_same_head(brain):
    """A reviewer shortfall is "NOT a pass; re-run the missing coverage". Reusing it would forbid
    exactly that re-run until an unrelated push, so only PASS and BLOCKED are reused."""
    panel = Panel("INCONCLUSIVE")
    assert _judge(panel, "c" * 40)["conclusive"] is False
    panel.verdict = "PASS"
    rerun = _judge(panel, "c" * 40)
    assert (rerun["status"], rerun["verdict"]) == ("executed", "PASS"), rerun
    assert rerun["inconclusive_at_head"] == 1 and len(panel.calls) == 2, rerun
    assert _judge(panel, "c" * 40)["status"] == "reused"


def test_a_worktree_at_another_commit_is_refused_and_nothing_is_recorded(brain):
    panel = Panel("PASS")
    out = adversarial.review_at_head(
        TARGET,
        "d" * 40,
        reviewers=REVIEWERS,
        worktree="/wt/stale",
        head_fn=lambda worktree: "e" * 40,
        review_fn=panel,
    )
    assert out["status"] == "head_mismatch" and out["observed_head"] == "e" * 40, out
    assert panel.calls == [], panel.calls
    assert adversarial.recorded_verdict(TARGET, "d" * 40, REVIEWERS)["state"] == "none"


def test_an_unreadable_brain_is_unknown_not_none_and_the_panel_still_runs(brain):
    panel = Panel("PASS")
    out = _judge(panel, "f" * 40, lookup_fn=lambda *a: {"state": "unknown", "error": "locked"})
    assert (out["status"], out["memo"]) == ("executed", "unknown"), out
    assert out["inconclusive_at_head"] is None and out["memo_error"] == "locked", out


def test_findings_are_served_only_while_the_artifact_matches_its_recorded_hash(brain):
    panel = Panel("BLOCKED")
    _judge(panel, "a" * 40)
    path = adversarial._panel_artifact_path(adversarial.panel_key(TARGET, "a" * 40, REVIEWERS))
    doc = json.loads(path.read_text())
    doc["result"]["blockers"] = []
    path.write_text(json.dumps(doc))
    reused = _judge(panel, "a" * 40)
    assert reused["status"] == "reused" and reused["verdict"] == "BLOCKED", reused
    assert reused["result"] is None, reused  # the verdict stands; edited findings are not served


@pytest.mark.parametrize("target,head", [("o/r", "a" * 40), (TARGET, "abc123"), (TARGET, "")])
def test_a_target_or_head_that_cannot_key_a_verdict_is_refused(brain, target, head):
    assert adversarial.review_at_head(target, head, reviewers=REVIEWERS)["status"] == "invalid"


def test_the_cli_reports_a_recorded_verdict_without_running_the_panel(brain, capsys):
    _judge(Panel("BLOCKED"), "a" * 40)
    argv = ["review", "--target", TARGET, "--head", "a" * 40, "--reviewers", "vibe,gemini"]
    assert adversarial.main(argv + ["--lookup-only"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["state"], out["verdict"]) == ("found", "BLOCKED"), out
    assert adversarial.main(["review", "--target", TARGET, "--head", "zz", "--lookup-only"]) == 2


def _blocked_followup():
    return {
        "key": adversarial.panel_key(TARGET, "a" * 40, REVIEWERS),
        "verdict": "BLOCKED",
        "reviewers": REVIEWERS,
        "result": {"blockers": [{"severity": "critical", "finding": "policy fails open"}]},
    }


def _followup_boxes(body: str) -> tuple[list[str], list[str]]:
    tasks_section = body.split("## Tasks\n\n", 1)[1].split("\n\n## ", 1)[0]
    criteria_section = body.split("## Acceptance criteria\n\n", 1)[1]
    task_boxes = [line for line in tasks_section.splitlines() if line.startswith("- [ ]")]
    criterion_boxes = [line for line in criteria_section.splitlines() if line.startswith("- [ ]")]
    return task_boxes, criterion_boxes


def _assert_followup_box_wording(body: str) -> None:
    task_boxes, criterion_boxes = _followup_boxes(body)
    assert len(task_boxes) == 2, task_boxes
    assert len(criterion_boxes) == 1, criterion_boxes
    for box in task_boxes + criterion_boxes:
        lowered = box.lower()
        assert "merged" not in lowered, box
        assert "closing comment" not in lowered, box
    criterion = criterion_boxes[0].lower()
    assert "regression test" in criterion and "before the fix" in criterion, criterion_boxes
    assert "comment on this issue" in criterion, criterion_boxes


def _followup_issue_body(outcome=None) -> str:
    body = adversarial.followup_body(TARGET, "a" * 40, outcome or _blocked_followup())
    _assert_followup_box_wording(body)
    return body


def test_followup_boxes_can_all_be_met_before_the_merge():
    _assert_followup_box_wording(adversarial.followup_body(TARGET, "a" * 40, _blocked_followup()))


@pytest.mark.parametrize(
    ("finding", "place"),
    [
        (
            {"finding": "`src/pkg/io.py:86` mixes currencies; io.py has no check"},
            "`src/pkg/io.py:86`",
        ),
        ({"finding": "the gate is skipped", "file": ".github/workflows/gate.yml"}, "gate.yml`"),
        ({"finding": "the gate is skipped"}, f"`{TARGET}`"),
        ({"finding": "Node.js ignores the timeout"}, f"`{TARGET}`"),
        ({"finding": "io.py:9 mixes currencies, see src/pkg/io.py:86"}, "in `src/pkg/io.py:86`"),
    ],
)
@pytest.mark.parametrize("passed", [False, True])
def test_the_format_check_accepts_the_text_as_filed(finding, place, passed, monkeypatch):
    """A refused text is rewritten by a model, which split "fixed, or no defect" into two boxes (#2221)."""
    findings = [{"severity": "high", "confidence": 0.9, **finding}]
    outcome = {**_blocked_followup(), "result": {"blockers": findings}}
    body = adversarial.followup_body(
        TARGET, "a" * 40, outcome, passed_findings=findings if passed else None
    )
    guard = paths.REPO_ROOT / ".github/scripts/issue_format.py"
    spec = importlib.util.spec_from_file_location("followup_issue_format", guard)
    issue_format = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, issue_format)
    spec.loader.exec_module(issue_format)
    report = issue_format.validate(body)
    assert report.ok, report.problems
    assert f"{finding['finding']}\n\n## Scope\n" in body
    task_boxes, criterion_boxes = _followup_boxes(body)
    assert all(place in box for box in task_boxes), task_boxes
    assert len(task_boxes) == 2 and len(criterion_boxes) == 1
    assert "{where}" not in body and "`io.py" not in " ".join(task_boxes)


class FollowupGitHub:
    """A disposable remote store; a create may commit without delivering its response."""

    def __init__(self):
        self.calls = []
        self.issues = []
        self.search_reply = None
        self.create_response = "ok"
        self.visible = True
        self.fail_source_lookup = False

    def __call__(self, cmd):
        self.calls.append(cmd)
        verb = cmd[1:3]
        if verb == ["issue", "list"]:
            if self.search_reply is not None:
                code, body = self.search_reply
                return subprocess.CompletedProcess(cmd, code, body, "search unavailable")
            reply = json.dumps(self.issues if self.visible else [])
        elif verb == ["label", "list"]:
            reply = json.dumps([{"name": "priority:high"}])
        elif verb == ["issue", "create"]:
            self.issues.append(
                {
                    "number": 90,
                    "title": cmd[cmd.index("--title") + 1],
                    "body": cmd[cmd.index("--body") + 1],
                }
            )
            if self.create_response == "timeout":
                raise subprocess.TimeoutExpired(cmd, 30)
            if self.create_response == "failed":
                return subprocess.CompletedProcess(cmd, 1, "", "response lost")
            reply = (
                "invalid response"
                if self.create_response == "malformed"
                else "https://github.com/o/r/issues/90\n"
            )
        elif verb == ["pr", "view"]:
            if self.fail_source_lookup:
                raise OSError("source lookup failed")
            reply = json.dumps({"closingIssuesReferences": []})
        else:
            raise AssertionError(f"unexpected mutation: {cmd}")
        return subprocess.CompletedProcess(cmd, 0, reply, "")

    @property
    def creates(self):
        return sum(cmd[1:3] == ["issue", "create"] for cmd in self.calls)


def _file_blocked(gh):
    return adversarial.file_followup(TARGET, "a" * 40, _blocked_followup(), gh=gh)


@pytest.mark.parametrize(
    "reply",
    [(1, "[]"), (0, ""), (0, "bad JSON"), (0, "{}"), (0, "[{}]")],
)
def test_followup_search_failure_or_malformed_result_never_creates(brain, reply):
    gh = FollowupGitHub()
    gh.search_reply = reply
    out = _file_blocked(gh)
    assert out["filed"] is False and "error" in out, out
    assert gh.creates == 0, gh.calls
    gh.search_reply = None
    assert _file_blocked(gh)["issue"] == 90  # a read failure does not latch a create attempt
    assert gh.creates == 1


@pytest.mark.parametrize("response", ["failed", "timeout", "malformed"])
def test_followup_ambiguous_create_reconciles_before_any_retry(brain, response):
    gh = FollowupGitHub()
    gh.create_response = response
    first = _file_blocked(gh)
    assert first["filed"] is False and "error" in first, first
    record = adversarial._followup_record_path(_blocked_followup()["key"])
    assert record.exists(), "an ambiguous create must leave a durable pending receipt"
    assert json.loads(record.read_text())["state"] == "create_pending"
    # GitHub search can lag. Even several successful empty searches cannot justify another POST.
    gh.visible = False
    for _ in range(3):
        retry = _file_blocked(gh)
        assert retry["filed"] is False and retry.get("state") == "create_pending", retry
    gh.visible = True
    reconciled = _file_blocked(gh)
    assert reconciled["filed"] is False and reconciled["issue"] == 90, reconciled
    assert _file_blocked(gh)["issue"] == 90
    assert gh.creates == 1, gh.calls


def test_followup_reconciles_only_the_same_panel_key(brain):
    gh = FollowupGitHub()
    gh.create_response = "failed"
    _file_blocked(gh)
    body = gh.issues[0]["body"]
    gh.issues[0]["body"] = body.replace(_blocked_followup()["key"], "another-panel")
    out = _file_blocked(gh)
    assert out.get("state") == "create_pending" and "issue" not in out, out
    assert gh.creates == 1
    gh.issues[0]["body"] = body
    assert _file_blocked(gh)["issue"] == 90


def test_followup_remote_record_is_reused_without_a_local_receipt(brain):
    gh = FollowupGitHub()
    gh.issues = [
        {
            "number": 90,
            "title": adversarial.FOLLOWUP_TITLE.format(target=TARGET, short="a" * 7),
            "body": _followup_issue_body(),
        }
    ]
    out = _file_blocked(gh)
    assert out["filed"] is False and out["issue"] == 90, out
    assert gh.creates == 0
    gh.visible = False
    assert _file_blocked(gh)["issue"] == 90


@pytest.mark.parametrize("duplicate", [False, True])
def test_followup_incomplete_or_duplicate_search_refuses_create(brain, duplicate):
    gh = FollowupGitHub()
    if duplicate:
        gh.issues = [
            {
                "number": n,
                "title": adversarial.FOLLOWUP_TITLE.format(target=TARGET, short="a" * 7),
                "body": _followup_issue_body(),
            }
            for n in (90, 91)
        ]
    else:
        gh.issues = [{"number": n, "title": "other title", "body": ""} for n in range(1, 101)]
    out = _file_blocked(gh)
    assert out["filed"] is False and "error" in out, out
    assert gh.creates == 0


@pytest.mark.parametrize("contents", ["broken JSON", "null", "[]", '{"key":"another-panel"}'])
def test_followup_corrupt_record_never_authorizes_another_create(brain, contents):
    gh = FollowupGitHub()
    path = adversarial._followup_record_path(_blocked_followup()["key"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)
    out = _file_blocked(gh)
    assert out["filed"] is False and "error" in out, out
    assert gh.creates == 0, gh.calls


def test_followup_persistence_failure_prevents_create(brain, monkeypatch):
    gh = FollowupGitHub()

    def fail(path, value):
        raise OSError("state storage unavailable")

    monkeypatch.setattr(adversarial, "_write_followup_record", fail)
    out = _file_blocked(gh)
    assert out["filed"] is False and "error" in out, out
    assert gh.creates == 0


def test_followup_success_survives_failed_receipt_write(brain, monkeypatch):
    gh = FollowupGitHub()
    write = adversarial._write_followup_record

    def fail_receipt(path, value):
        if value.get("issue"):
            raise OSError("receipt write failed")
        write(path, value)

    monkeypatch.setattr(adversarial, "_write_followup_record", fail_receipt)
    assert "error" in _file_blocked(gh)
    monkeypatch.setattr(adversarial, "_write_followup_record", write)
    assert _file_blocked(gh)["issue"] == 90
    assert gh.creates == 1


def test_followup_filing_is_recorded_before_source_disposition(brain):
    gh = FollowupGitHub()
    gh.fail_source_lookup = True
    out = _file_blocked(gh)
    assert out["filed"] is True and out["issue"] == 90 and "error" in out, out
    gh.visible = False
    again = _file_blocked(gh)
    assert again["filed"] is False and again["issue"] == 90, again
    assert gh.creates == 1


def _followup_process(state, started, release, results, *, crash=False):
    """Fresh process, real lock and persistence, fake GitHub mutation recorded outside its memory."""
    os.environ["ORCH_STATE_DIR"] = state
    gh = FollowupGitHub()

    def run(cmd):
        if cmd[1:3] == ["issue", "create"]:
            with (Path(state) / "creates.log").open("a") as stream:
                stream.write("create\n")
                stream.flush()
                os.fsync(stream.fileno())
            if crash:
                os._exit(27)
            if not started.is_set():
                started.set()
                assert release.wait(10), "worker not released"
        return gh(cmd)

    results.put(_file_blocked(run))


def test_followup_concurrent_processes_create_at_most_once(brain):
    ctx = multiprocessing.get_context("spawn")
    started, release, results = ctx.Event(), ctx.Event(), ctx.Queue()
    owner = ctx.Process(target=_followup_process, args=(str(brain), started, release, results))
    contender = ctx.Process(target=_followup_process, args=(str(brain), started, release, results))
    try:
        owner.start()
        assert started.wait(10), "owner did not reach create"
        contender.start()
        contender.join(10)
        assert contender.exitcode == 0, "contender failed or waited behind the lock"
        release.set()
        owner.join(10)
        assert owner.exitcode == 0
        outputs = [results.get(timeout=5), results.get(timeout=5)]
        assert sum(out["filed"] for out in outputs) == 1, outputs
        assert (brain / "creates.log").read_text().splitlines() == ["create"]
        gh = FollowupGitHub()
        assert _file_blocked(gh)["issue"] == 90 and gh.creates == 0
    finally:
        release.set()
        for proc in (owner, contender):
            if proc.pid is not None:
                if proc.is_alive():
                    proc.terminate()
                proc.join(5)
        results.close()


def test_followup_crashed_process_keeps_pending_create_and_releases_lock(brain):
    ctx = multiprocessing.get_context("spawn")
    started, release, results = ctx.Event(), ctx.Event(), ctx.Queue()
    proc = ctx.Process(
        target=_followup_process,
        args=(str(brain), started, release, results),
        kwargs={"crash": True},
    )
    try:
        proc.start()
        proc.join(10)
        assert proc.exitcode == 27, "create crash did not occur"
        gh = FollowupGitHub()
        out = _file_blocked(gh)
        assert out.get("state") == "create_pending", out
        assert gh.creates == 0
        outcome = _blocked_followup()
        gh.issues = [
            {
                "number": 90,
                "title": adversarial.FOLLOWUP_TITLE.format(target=TARGET, short="a" * 7),
                "body": _followup_issue_body(outcome),
            }
        ]
        assert _file_blocked(gh)["issue"] == 90
        assert gh.creates == 0
        assert (brain / "creates.log").read_text().splitlines() == ["create"]
    finally:
        if proc.is_alive():
            proc.terminate()
        proc.join(5)
        results.close()


def test_further_findings_are_kept_and_do_not_change_the_verdict(monkeypatch):
    cited_finding = "src/pkg/io.py:9 treats the closing brace '}' as a separator"
    payload = {
        "blocker": False,
        "severity": "low",
        "finding": "minor nit",
        "confidence": 0.5,
        "others": [
            {"severity": "high", "finding": cited_finding},
            {"severity": "bogus", "finding": "skip me"},
            {"severity": "medium", "finding": {"detail": "not finding text"}},
            {"severity": "medium", "finding": 42},
        ],
    }
    monkeypatch.setattr(adversarial, "_capability_heartbeat", lambda: None)
    monkeypatch.setattr(adversarial, "_git_write_boundary", lambda *a: {"protect": [], "allow": []})

    def offload(agent, prompt, **kwargs):
        return {"output": json.dumps(payload)}

    monkeypatch.setattr(adversarial.dispatcher, "offload", offload)
    out = adversarial.review("/wt", ["codex"], "ctx", veto_threshold=1, further_findings=True)
    assert out["verdict"] == "PASS"
    assert out["blockers"] == []
    stored = out["by_reviewer"]["codex"]
    assert stored["others"] == [{"severity": "high", "finding": cited_finding}]


def test_storage_without_others_fails_further_findings_check(monkeypatch):
    """Deliberate break: omitting `others` at storage must make the keeper test fail."""
    payload = {
        "blocker": False,
        "severity": "low",
        "finding": "minor nit",
        "others": [{"severity": "high", "finding": "src/a.py:1 bug"}],
    }
    monkeypatch.setattr(adversarial, "_capability_heartbeat", lambda: None)
    monkeypatch.setattr(adversarial, "_git_write_boundary", lambda *a: {"protect": [], "allow": []})
    monkeypatch.setattr(
        adversarial.dispatcher,
        "offload",
        lambda *a, **k: {"output": json.dumps(payload)},
    )

    def drop_others(raw):
        kept = dict(raw)
        kept.pop("others", None)
        return kept

    monkeypatch.setattr(adversarial, "_normalize_stored_verdict", drop_others)
    out = adversarial.review("/wt", ["codex"], "ctx", veto_threshold=1, further_findings=True)
    assert "others" not in (out["by_reviewer"].get("codex") or {})


@pytest.mark.parametrize(
    "others",
    [
        None,
        "not-a-list",
        [{"severity": "medium", "finding": ""}, {"severity": "low", "finding": "x"}],
    ],
)
def test_an_answer_without_others_is_read_as_before(monkeypatch, others):
    payload = {
        "blocker": True,
        "severity": "high",
        "finding": "main problem",
        "confidence": 0.9,
    }
    if others is not None:
        payload["others"] = others
    monkeypatch.setattr(adversarial, "_capability_heartbeat", lambda: None)
    monkeypatch.setattr(adversarial, "_git_write_boundary", lambda *a: {"protect": [], "allow": []})
    monkeypatch.setattr(
        adversarial.dispatcher,
        "offload",
        lambda *a, **k: {"output": json.dumps(payload)},
    )
    out = adversarial.review("/wt", ["codex"], "ctx", further_findings=True)
    stored = out["by_reviewer"]["codex"]
    assert stored["finding"] == "main problem"
    if others is None or not isinstance(others, list):
        assert "others" not in stored
    else:
        assert stored.get("others") == [{"severity": "low", "finding": "x"}]


@pytest.mark.parametrize("passed", [False, True])
def test_the_issue_lists_at_most_two_findings(monkeypatch, passed):
    others = [
        {"severity": "critical", "finding": 42},
        {"severity": "high", "finding": " "},
        {"severity": "unknown", "finding": "not a ranked finding"},
        {"severity": "low", "finding": "low only"},
        {"severity": "medium", "finding": "first medium in src/a.py:1"},
        {"severity": "medium", "finding": "second medium"},
        {"severity": "medium", "finding": "third medium"},
    ]
    main = [{"severity": "medium" if passed else "high", "finding": "main in src/main.py:2"}]
    outcome = {
        **_blocked_followup(),
        "verdict": "PASS" if passed else "BLOCKED",
        "result": {
            "blockers": [] if passed else main,
            "by_reviewer": {"codex": {"others": others}},
        },
    }
    body = adversarial.followup_body(
        TARGET, "a" * 40, outcome, passed_findings=main if passed else None
    )
    assert "src/main.py:2\n\n### Further finding of the same reading" in body
    assert "first medium in src/a.py:1" in body
    assert "second medium" not in body
    assert "3 further findings from the same reading were omitted" in body
    assert "Only the findings above" in body
    task_boxes, criterion_boxes = _followup_boxes(body)
    assert len(task_boxes) == 4 and len(criterion_boxes) == 2
    assert all("src/a.py:1" in box for box in task_boxes[-2:])
    assert "further finding" in criterion_boxes[-1]
    guard = paths.REPO_ROOT / ".github/scripts/issue_format.py"
    spec = importlib.util.spec_from_file_location("issue_format_further", guard)
    issue_format = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, issue_format)
    spec.loader.exec_module(issue_format)
    report = issue_format.validate(body)
    assert report.ok, report.problems


def test_only_the_first_codex_reading_asks_for_others(monkeypatch):
    prompts: dict[str, str] = {}
    monkeypatch.setattr(adversarial, "_capability_heartbeat", lambda: None)
    monkeypatch.setattr(adversarial, "_git_write_boundary", lambda *a: {"protect": [], "allow": []})

    def offload(agent, prompt, **kwargs):
        prompts[agent] = prompt
        return {"output": '{"blocker": false, "severity": "none", "others": []}'}

    monkeypatch.setattr(adversarial.dispatcher, "offload", offload)
    baseline = adversarial.refute_prompt("ctx", further_findings=False)
    longer = adversarial.refute_prompt("ctx", further_findings=True)
    assert '"others"' not in baseline and '"others"' in longer
    assert "Each entry in others must cite a file:line" in longer
    adversarial.review("/wt", ["codex", "gemini"], "ctx", further_findings=True)
    assert '"others"' in prompts["codex"]
    assert prompts["gemini"] == baseline
    adversarial.review("/wt", [adversarial.SECOND_READER_AGENT], "ctx", further_findings=False)
    assert '"others"' not in prompts[adversarial.SECOND_READER_AGENT]


def test_a_merged_change_is_read_against_newer_main(monkeypatch, tmp_path):
    """On 2026-12-31, 6 of 20 further findings named faults that main had lost days before."""

    def git(*args: str) -> str:
        ident = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
        done = subprocess.run(
            ["git", "-C", str(tmp_path), *ident, *args], capture_output=True, text=True, check=True
        )
        return done.stdout.strip()

    prompts: list[str] = []

    def offload(_agent, prompt, **_kwargs):
        prompts.append(prompt)
        return {"output": '{"blocker": false, "severity": "none"}', "exit": 0}

    monkeypatch.setattr(adversarial, "_capability_heartbeat", lambda: None)
    monkeypatch.setattr(adversarial, "_git_write_boundary", lambda *a: {"protect": [], "allow": []})
    monkeypatch.setattr(adversarial.dispatcher, "offload", offload)

    git("init", "-q")
    commits = []
    for name in ("base", "merged", "newer"):
        git("commit", "-q", "--allow-empty", "-m", name)
        commits.append(git("rev-parse", "HEAD"))
    _base, merged, newer = commits

    def asked(head: str, main: str) -> bool:
        git("update-ref", "refs/remotes/origin/main", main)
        git("checkout", "-q", "--detach", head)
        adversarial.review(str(tmp_path), ["codex"], "ctx", further_findings=True)
        told = "git show origin/main:" in prompts[-1]
        # pass_followups looks the cited line up in the reviewed commit, so that is where it counts.
        assert told == ("file:line as it stands in this worktree" in prompts[-1])
        return told

    assert asked(merged, newer)  # merged earlier, main moved on
    assert not asked(newer, newer)  # merged just now: both are the same code
    assert not asked(newer, merged)  # not merged yet: main cannot have its faults


def test_claude_as_first_reader_gets_its_own_command(monkeypatch, tmp_path):
    prompts: list[tuple[str, str]] = []
    ranges = {"branch": ("a" * 40, "b" * 40), "squash": ("c" * 40, "d" * 40)}
    scenario = {"name": "branch"}
    worktree = str(tmp_path)

    def offload(agent, prompt, **kwargs):
        prompts.append((agent, prompt))
        return {"output": "[]", "exit": 0}

    monkeypatch.setattr(adversarial, "review_command_range", lambda _wt: ranges[scenario["name"]])
    monkeypatch.setattr(adversarial, "_claude_code_review_session_proven", lambda *a, **k: True)
    monkeypatch.setattr(adversarial, "_capability_heartbeat", lambda: None)
    monkeypatch.setattr(adversarial, "_git_write_boundary", lambda *a: {"protect": [], "allow": []})
    monkeypatch.setattr(adversarial.dispatcher, "offload", offload)

    for name in ("branch", "squash"):
        scenario["name"] = name
        prompts.clear()
        adversarial.review(
            worktree, ["claude"], "merge context", veto_threshold=1, further_findings=True
        )
        base, head = ranges[name]
        assert [agent for agent, _prompt in prompts] == ["claude"]
        # The dispatcher puts text in front, so a bare slash command would never run as one.
        assert not prompts[0][1].startswith("/")
        assert f'skill "code-review", args "high {base}..{head}"' in prompts[0][1]

    # Half a range would let Claude review something else, so it is not asked at all.
    ranges["unread"] = ("", "e" * 40)
    scenario["name"] = "unread"
    prompts.clear()
    out = adversarial.review(
        worktree, ["claude"], "merge context", veto_threshold=1, further_findings=True
    )
    assert prompts == [] and out["verdict"] == adversarial.INCONCLUSIVE

    prompts.clear()
    adversarial.review(
        worktree, ["claude"], "merge context", veto_threshold=1, further_findings=False
    )
    assert prompts[0][0] == "claude"
    assert prompts[0][1] == adversarial.refute_prompt("merge context")


def test_the_command_answer_becomes_finding_and_others():
    body = """```json
[
  {"file": "src/a.py", "line": 10, "summary": "alpha", "severity": "important"},
  {"file": "src/b.py", "line": 2, "summary": "beta", "severity": "important"},
  {"file": "src/c.py", "line": 3, "summary": "charlie", "severity": "nit"},
  {"file": "src/d.py", "line": 4, "summary": "delta", "severity": "pre_existing"}
]
```"""
    verdict = adversarial.code_review_answer_to_verdict(body)
    assert verdict["finding"] == "src/a.py:10: alpha"
    assert verdict["severity"] == "high"
    assert verdict["blocker"] is True
    assert verdict["others"] == [
        {"severity": "high", "finding": "src/b.py:2: beta"},
        {"severity": "low", "finding": "src/c.py:3: charlie"},
    ]
    assert all("pre_existing" not in o["finding"] for o in verdict["others"])

    nit_only = adversarial.code_review_answer_to_verdict(
        '[{"file": "m.py", "line": 1, "summary": "style", "severity": "nit"}]'
    )
    panel = adversarial.aggregate_veto([nit_only], veto_threshold=1)
    assert panel["verdict"] == "PASS"


def _review_claude_command(monkeypatch, tmp_path, output: str, exit_code: int, session_ok: bool):
    monkeypatch.setattr(adversarial, "_capability_heartbeat", lambda: None)
    monkeypatch.setattr(adversarial, "_git_write_boundary", lambda *a: {"protect": [], "allow": []})
    monkeypatch.setattr(adversarial, "review_command_range", lambda _wt: ("a" * 40, "b" * 40))
    monkeypatch.setattr(
        adversarial,
        "_claude_code_review_session_proven",
        lambda *a, **k: session_ok,
    )
    monkeypatch.setattr(
        adversarial.dispatcher,
        "offload",
        lambda *a, **k: {"output": output, "exit": exit_code},
    )
    return adversarial.review(
        str(tmp_path),
        ["claude"],
        "context",
        veto_threshold=1,
        further_findings=True,
    )


def test_an_unreadable_or_unproven_command_answer_is_no_verdict(monkeypatch, tmp_path):
    assert (
        _review_claude_command(monkeypatch, tmp_path, "no json here", 0, True)["verdict"]
        == adversarial.INCONCLUSIVE
    )
    assert (
        _review_claude_command(monkeypatch, tmp_path, "[]", 1, True)["verdict"]
        == adversarial.INCONCLUSIVE
    )
    readable = '[{"file": "x.py", "line": 1, "summary": "bug", "severity": "important"}]'
    assert (
        _review_claude_command(monkeypatch, tmp_path, readable, 0, False)["verdict"]
        == adversarial.INCONCLUSIVE
    )


IMPORTANT = '{"file": "x.py", "line": 3, "summary": "bug", "severity": "important"}'
NIT = '{"file": "m.py", "line": 1, "summary": "style", "severity": "nit"}'


@pytest.mark.parametrize(
    "answer,exit_code,expected",
    [
        (f"load() returns [] when unreadable\n[{IMPORTANT}]", 0, "BLOCKED"),
        (
            f'[{NIT}, {{"file": "a.py", "line": null, "summary": "b", "severity": "important"}}]',
            0,
            "BLOCKED",
        ),
        (f"[{NIT}]\nOFFLOAD_INCOMPLETE: two files unread", 70, None),
        (f"[{IMPORTANT}]", 70, "BLOCKED"),
        ('[{"file": "x.py", "severity": "important"}]', 0, "BLOCKED"),
        ('[{"file": "x.py", "line": 3, "summary": "drops rows"}]', 0, None),
        ("The function returns [] here, and I stopped.", 0, None),
        ("Nothing found.\n```json\n[]\n```", 0, "PASS"),
        ("[]", 0, "PASS"),
        ('[{"file": "x.py", "line": 3, "summary": "old", "severity": "pre_existing"}]', 0, "PASS"),
    ],
)
def test_a_command_answer_passes_only_when_it_is_whole_and_understood(answer, exit_code, expected):
    verdict = adversarial.code_review_answer_to_verdict(answer, exit_code=exit_code)
    panel = adversarial.aggregate_veto([verdict], veto_threshold=1) if verdict else {}
    assert panel.get("verdict") == expected, verdict


def _session_record(folder, *parts):
    folder.mkdir(parents=True)
    rows = [json.dumps({"message": {"content": [part]}}) for part in parts]
    (folder / "s.jsonl").write_text("\n".join(["{not json", '{"message": "text"}', *rows]))


def test_the_proof_is_the_call_itself_in_the_folder_claude_writes(monkeypatch, tmp_path):
    import adapters

    monkeypatch.setattr(adapters, "CLAUDE_PROJECTS", tmp_path / "projects")
    call = {"type": "tool_use", "id": "1", "name": "Skill", "input": {"skill": "code-review"}}
    done = 'Skill "code-review" completed (forked execution).'
    answered = {"type": "tool_result", "tool_use_id": "1", "content": done}
    quoted = {"type": "tool_result", "tool_use_id": "9", "content": json.dumps(call) + done}
    for name, parts, proven in (
        ("panel-o__r-1-abc", (call, answered), True),  # the name of a real review checkout
        ("only-called", (call,), False),
        ("only-quoted", (quoted,), False),
    ):
        worktree = tmp_path / name
        worktree.mkdir()
        encoded = "".join(
            c if c.isascii() and c.isalnum() else "-" for c in str(worktree.resolve())
        )
        _session_record(tmp_path / "projects" / encoded, *parts)
        assert adversarial._claude_code_review_session_proven(str(worktree)) is proven, name


def test_only_claude_may_write_its_session_record_and_only_for_this_checkout(monkeypatch, tmp_path):
    import adapters

    # CI runs on Linux, where the boundary itself does not exist.
    monkeypatch.setattr(adapters, "write_boundary_unenforceable", lambda agent: None)

    worktree = tmp_path / "review__tree"
    worktree.mkdir()
    subprocess.run(["git", "init", "-q", str(worktree)], check=True)
    record = str(adapters._claude_project_dir(worktree))
    assert adversarial._git_write_boundary("claude", str(worktree))["allow"] == [record]
    assert adversarial._git_write_boundary("gemini", str(worktree))["allow"] == []


def test_the_first_readers_further_findings_count_as_named_by_it():
    outcome = {
        "by_reviewer": {
            "codex": {
                "blocker": True,
                "severity": "high",
                "finding": "src/a.py:10 one",
                "others": [{"severity": "medium", "finding": "src/b.py:20 two"}],
            }
        }
    }
    named = [row["finding"] for row in adversarial._extract_findings(outcome, "codex")]
    assert named == ["src/a.py:10 one", "src/b.py:20 two"]
