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


def test_evaluate_happy_path_with_stubbed_github():
    head = "cafebabe" + "0" * 32

    def gh(argv: list[str]):
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [{"sha": head, "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}}}]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[:2] == ["run", "list"]:
            return [{"databaseId": 42, "headSha": head, "conclusion": "success"}]
        if argv[:2] == ["run", "view"]:
            return {
                "jobs": [
                    {"name": wake.MEASURE_JOB, "conclusion": "success"},
                    {"name": wake.RECORD_JOB, "conclusion": "success"},
                ]
            }
        if argv[:2] == ["search", "prs"] and "state:open" in argv:
            return [
                {
                    "number": 99,
                    "title": wake.DOCS_PR_SEARCH,
                    "isDraft": False,
                    "state": "OPEN",
                    "createdAt": "2026-12-30T13:00:00Z",
                    "body": f"`{wake.RECORDER_MARKER}` on ci.yml",
                }
            ]
        if argv[:2] == ["search", "prs"]:
            return []
        raise AssertionError(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is True
    assert result["docs_pr"]["number"] == 99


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
