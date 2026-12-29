"""Offline tests for the #2072 park-triage wake probe rail."""

import json

import dev_tool_lint_baseline_wake as wake


def test_park_triage_probe_points_at_ready_flag():
    assert wake.PARK_TRIAGE_WAKE_PROBE == {
        "kind": "state_json",
        "path": wake.STATE_REL,
        "key": "ready",
        "op": "eq",
        "value": True,
    }


def _expected_docs_head_branch(merge_sha: str) -> str:
    return f"chore/lint-baseline-{merge_sha[:12]}"


def _happy_gh(head: str):
    def gh(argv: list[str]):
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [{"sha": head, "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}}}]
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits/{head}"):
            return {"files": [{"filename": wake.PIN_PATH}]}
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {
                "status": "ahead",
                "files": [{"filename": wake.PIN_PATH}],
                "commits": [
                    {
                        "sha": head,
                        "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    }
                ],
            }
        if argv[:2] == ["run", "list"]:
            return [{"databaseId": 42, "headSha": head, "conclusion": "success", "event": "push"}]
        if argv[:2] == ["run", "view"]:
            return {
                "jobs": [
                    {"name": wake.MEASURE_JOB, "conclusion": "success"},
                    {"name": wake.RECORD_JOB, "conclusion": "success"},
                ]
            }
        if argv[:2] == ["pr", "list"] and "open" in argv:
            head_idx = argv.index("--head")
            assert argv[head_idx + 1] == _expected_docs_head_branch(head)
            assert ":" not in argv[head_idx + 1]
            return [
                {
                    "number": 99,
                    "title": wake.DOCS_PR_SEARCH,
                    "isDraft": False,
                    "state": "OPEN",
                    "createdAt": "2026-12-30T13:00:00Z",
                    "body": f"After `{head}` on `main`. `{wake.RECORDER_MARKER}` on ci.yml",
                }
            ]
        if argv[:2] == ["pr", "list"]:
            return []
        raise AssertionError(argv)

    return gh


def test_evaluate_happy_path_with_stubbed_github():
    head = "cafebabe" + "0" * 32
    result = wake.evaluate(gh_fn=_happy_gh(head))
    assert result["ready"] is True
    assert result["docs_pr"]["number"] == 99


def test_evaluate_rejects_failed_ci():
    head = "deadbeef" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["run", "list"]:
            return [{"databaseId": 1, "headSha": head, "conclusion": "failure", "event": "push"}]
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "CI conclusion" in result["reason"]


def test_evaluate_rejects_missing_lint_jobs():
    head = "facade00" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["run", "view"]:
            return {"jobs": [{"name": wake.RECORD_JOB, "conclusion": "success"}]}
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "missing jobs" in result["reason"]


def test_evaluate_rejects_draft_docs_pr():
    head = "0badcafe" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["pr", "list"] and "open" in argv:
            return [
                {
                    "number": 12,
                    "title": wake.DOCS_PR_SEARCH,
                    "isDraft": True,
                    "state": "OPEN",
                    "createdAt": "2026-12-30T13:00:00Z",
                    "body": f"`{head}` `{wake.RECORDER_MARKER}`",
                }
            ]
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "no open" in result["reason"]


def test_evaluate_rejects_manual_baseline_pr_in_interval():
    head = "feedface" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["pr", "list"] and "merged" in argv:
            return [
                {
                    "number": 50,
                    "title": "docs: refresh recorded measurements",
                    "body": "manual baseline refresh",
                    "mergedAt": "2026-12-30T12:30:00Z",
                }
            ]
        if argv[:2] == ["pr", "view"]:
            return {"files": [{"path": wake.BASELINE_DOC}]}
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "manual baseline PR" in result["reason"]


def test_state_path_honors_empty_orch_state_dir(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ORCH_STATE_DIR", "")
    assert wake.state_path() == home / ".codex" / "orchestrator" / wake.STATE_REL


def test_refresh_writes_state_json(tmp_path):
    def gh(_argv):
        return []

    evaluation = {"ready": False, "reason": "fixture", "evaluated_at": 1}
    wake.write_state(evaluation, state_dir=tmp_path)
    path = tmp_path / wake.STATE_REL
    assert json.loads(path.read_text(encoding="utf-8"))["reason"] == "fixture"

    merged = wake.refresh(gh_fn=lambda _a: [], state_dir=tmp_path)
    assert merged["ready"] is False
    assert json.loads(path.read_text(encoding="utf-8"))["ready"] is False
