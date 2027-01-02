"""Offline tests for the #2072 park-triage wake probe rail."""

import base64
import json
import subprocess
import sys
from pathlib import Path

import pytest

import cadence_registry
import dev_tool_lint_baseline_wake as wake
import paths

ANCHOR = wake.AFTER_MERGE_SHA + "0" * 32
SAMPLE_PINS_TEXT = "\n".join(f"{key}=1.2.3" for key in wake.REQUIRED_PIN_KEYS) + "\n"
PARENT_PINS_TEXT = "\n".join(f"{key}=1.2.2" for key in wake.REQUIRED_PIN_KEYS) + "\n"
SAMPLE_MARKER = (
    "<!-- measured-with: " + " ".join(f"{tool}=1.2.3" for tool in wake.REQUIRED_TOOLS) + " -->"
)


def _pin_file_b64(ref: str, head: str) -> dict[str, str]:
    text = PARENT_PINS_TEXT if ref == ANCHOR else SAMPLE_PINS_TEXT
    return _b64(text)


def test_evaluate_reports_github_unavailable():
    def gh(_argv: list[str]):
        raise RuntimeError("gh: set GH_TOKEN")

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "github unavailable" in result["reason"]


def test_evaluate_precondition_no_pin_change_after_anchor():
    """Live main has no qualifying sync yet; evaluate must stay not-ready with this reason."""

    def gh(_argv: list[str]):
        return []

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert wake.PIN_PATH in result["reason"]
    assert wake.AFTER_MERGE_SHA in result["reason"]
    assert result["park_triage_probe"] == wake.PARK_TRIAGE_WAKE_PROBE


def test_first_pin_merge_none_when_compare_not_ahead_of_anchor():
    head = "ebfba033" + "0" * 32

    def gh(argv: list[str]):
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [{"sha": head}]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "identical"}
        raise AssertionError(argv)

    assert wake.first_pin_merge_after(gh_fn=gh) is None


def test_walk_first_parent_chain_empty_when_head_hits_stop_prefix():
    stop = wake.AFTER_MERGE_SHA

    def gh(argv: list[str]):
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [{"sha": stop + "0" * 32, "parents": []}]
        raise AssertionError(argv)

    assert wake._walk_first_parent_chain(gh_fn=gh, stop_prefix=stop) == []


def test_walk_first_parent_chain_breaks_when_parent_sha_missing():
    only = "ddd" + "0" * 37

    def gh(argv: list[str]):
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [{"sha": only, "parents": [{}]}]
        raise AssertionError(argv)

    chain = wake._walk_first_parent_chain(gh_fn=gh)
    assert len(chain) == 1 and chain[0]["sha"] == only


def test_walk_first_parent_chain_stops_on_empty_parents_list():
    tip = "eee" + "0" * 37

    def gh(argv: list[str]):
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [{"sha": tip, "parents": []}]
        raise AssertionError(argv)

    chain = wake._walk_first_parent_chain(gh_fn=gh)
    assert len(chain) == 1 and chain[0]["sha"] == tip


def test_walk_first_parent_chain_breaks_when_parent_row_not_in_fetched_batch():
    tip, missing_parent = "aaa" + "0" * 37, "bbb" + "0" * 37

    def gh(argv: list[str]):
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            sha = argv[1].split("sha=", 1)[1].split("&", 1)[0]
            if sha == "main":
                return [{"sha": tip, "parents": [{"sha": missing_parent}]}]
            if sha == missing_parent:
                return [{"sha": "ccc" + "0" * 37, "parents": []}]
            return []
        raise AssertionError(argv)

    chain = wake._walk_first_parent_chain(gh_fn=gh)
    assert [row["sha"] for row in chain] == [tip]


def test_candidate_pin_merge_skips_commits_not_ahead_of_anchor():
    after = wake.AFTER_MERGE_SHA
    older = "111" + "0" * 37

    def gh(argv: list[str]):
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "behind"}
        raise AssertionError(argv)

    rows = [
        {
            "sha": older,
            "parents": [{"sha": after + "0" * 32}],
            "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
        }
    ]
    assert wake._candidate_pin_merge_on_chain(rows, {older}, after, gh_fn=gh) is None


def test_candidate_pin_merge_skips_rows_whose_sha_prefix_matches_anchor():
    after = wake.AFTER_MERGE_SHA
    anchor_row_sha = after + "0" * 32

    def gh(argv: list[str]):
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        raise AssertionError(argv)

    rows = [
        {
            "sha": anchor_row_sha,
            "parents": [{"sha": "parent"}],
            "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
        }
    ]
    assert wake._candidate_pin_merge_on_chain(rows, {anchor_row_sha}, after, gh_fn=gh) is None


def test_first_pin_merge_uses_full_walk_when_stop_prefix_walk_empty():
    head = "feedbeef" + "0" * 32

    def gh(argv: list[str]):
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [{"sha": head, "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}}}]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            sha = argv[1].split("sha=", 1)[1].split("&", 1)[0]
            stop = wake.AFTER_MERGE_SHA
            if sha == "main":
                return [
                    {
                        "sha": head,
                        "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                        "parents": [{"sha": stop + "0" * 32}],
                    }
                ]
            if stop in argv[1]:
                return [{"sha": stop + "0" * 32, "parents": []}]
            return [
                {
                    "sha": head,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": stop + "0" * 32}],
                }
            ]
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{head}":
            return {"files": [{"filename": wake.PIN_PATH}], "parents": [{"sha": ANCHOR}]}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/contents/{wake.PIN_PATH}"):
            ref = argv[1].split("?ref=", 1)[1]
            return _pin_file_b64(ref, head)
        if (pulls := _maybe_merged_pr_pulls(argv)) is not None:
            return pulls
        raise AssertionError(argv)

    found = wake.first_pin_merge_after(gh_fn=gh)
    assert found is not None and found["merge_sha"] == head


def test_main_selftest_flag_invokes_selftest(monkeypatch):
    seen: list[str] = []

    def stub() -> None:
        seen.append("ok")

    monkeypatch.setattr(wake, "_selftest", stub)
    assert wake.main(["--selftest"]) == 0
    assert seen == ["ok"]


def test_run_for_head_ci_queries_commit_and_push_event():
    head = "aabbccdd" + "0" * 32
    seen: list[list[str]] = []

    def gh(argv: list[str]):
        seen.append(argv)
        if argv[:2] == ["run", "list"] and wake.CI_WORKFLOW in argv:
            assert "--commit" in argv
            assert argv[argv.index("--commit") + 1] == head
            assert "--event" in argv
            assert argv[argv.index("--event") + 1] == "push"
            return [{"databaseId": 1, "headSha": head, "conclusion": "success", "event": "push"}]
        raise AssertionError(argv)

    run = wake._run_for_head(wake.CI_WORKFLOW, head, gh_fn=gh)
    assert run is not None and run["databaseId"] == 1
    assert len(seen) == 1


def test_run_for_head_ci_ignores_workflow_dispatch_on_same_sha():
    head = "ddccbbaa" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["run", "list"] and wake.CI_WORKFLOW in argv:
            return [
                {
                    "databaseId": 9,
                    "headSha": head,
                    "conclusion": "success",
                    "event": "workflow_dispatch",
                },
                {
                    "databaseId": 10,
                    "headSha": head,
                    "conclusion": "success",
                    "event": "push",
                },
            ]
        raise AssertionError(argv)

    run = wake._run_for_head(wake.CI_WORKFLOW, head, gh_fn=gh)
    assert run is not None and run["databaseId"] == 10


def test_evaluate_reports_github_unavailable_mid_chain():
    head = "cafe0000" + "0" * 32
    anchor = wake.AFTER_MERGE_SHA + "0" * 32

    def gh(argv: list[str]):
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [
                {
                    "sha": head,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": anchor}],
                }
            ]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [
                {
                    "sha": head,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": anchor}],
                }
            ]
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{head}":
            return {"files": [{"filename": wake.PIN_PATH}], "parents": [{"sha": anchor}]}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/contents/{wake.PIN_PATH}"):
            ref = head
            if "?ref=" in argv[1]:
                ref = argv[1].split("?ref=", 1)[1]
            text = PARENT_PINS_TEXT if ref == anchor else SAMPLE_PINS_TEXT
            return _b64(text)
        if (pulls := _maybe_merged_pr_pulls(argv)) is not None:
            return pulls
        if argv[:2] == ["run", "list"]:
            raise RuntimeError("gh: rate limited")
        raise AssertionError(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "github unavailable" in result["reason"]


def test_park_triage_probe_points_at_ready_flag():
    assert wake.PARK_TRIAGE_WAKE_PROBE == {
        "kind": "state_json",
        "path": wake.STATE_REL,
        "key": "ready",
        "op": "eq",
        "value": True,
    }


def _expected_docs_head_branches(merge_sha: str) -> tuple[str, str]:
    return ("chore/lint-baseline", f"chore/lint-baseline-{merge_sha[:12]}")


def _b64(text: str) -> dict[str, str]:
    return {"content": base64.b64encode(text.encode("utf-8")).decode("ascii")}


def _merged_main_pr_pulls() -> list[dict[str, object]]:
    return [{"merged_at": "2026-12-30T12:00:00Z", "base": {"ref": "main"}}]


def _maybe_merged_pr_pulls(argv: list[str]) -> list[dict[str, object]] | None:
    if argv[0] == "api" and "/commits/" in argv[1] and argv[1].endswith("/pulls"):
        return _merged_main_pr_pulls()
    return None


def _happy_gh(
    head: str,
    docs_branch: str | None = None,
    *,
    docs_created_at: str = "2026-12-30T13:00:00Z",
):
    def gh(argv: list[str]):
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [
                {
                    "sha": head,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                }
            ]
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [
                {
                    "sha": head,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                },
                {
                    "sha": ANCHOR,
                    "commit": {"committer": {"date": "2026-12-24T12:00:00Z"}},
                    "parents": [],
                },
            ]
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{head}":
            return {"files": [{"filename": wake.PIN_PATH}], "parents": [{"sha": ANCHOR}]}
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[0] == "api" and "/commits/" in argv[1] and argv[1].endswith("/pulls"):
            return _merged_main_pr_pulls()
        if argv[:2] == ["run", "list"]:
            return [{"databaseId": 42, "headSha": head, "conclusion": "success", "event": "push"}]
        if argv[:2] == ["run", "view"]:
            return {
                "jobs": [
                    {"name": wake.MEASURE_JOB, "conclusion": "success"},
                    {
                        "name": wake.RECORD_JOB,
                        "conclusion": "success",
                        "completedAt": "2026-12-30T13:15:00Z",
                    },
                ]
            }
        if argv[:2] == ["pr", "list"] and "--state" in argv:
            state = argv[argv.index("--state") + 1]
            if state == "open":
                head_idx = argv.index("--head")
                assert argv[head_idx + 1] in _expected_docs_head_branches(head)
                assert ":" not in argv[head_idx + 1]
                if docs_branch is not None and argv[head_idx + 1] != docs_branch:
                    return []
                return [
                    {
                        "number": 99,
                        "title": wake.DOCS_PR_SEARCH,
                        "isDraft": False,
                        "state": "OPEN",
                        "createdAt": docs_created_at,
                        "body": f"After `{head}` on `main`. `{wake.RECORDER_MARKER}` on ci.yml",
                    }
                ]
            return []
        if argv[:2] == ["pr", "list"]:
            return []
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/contents/{wake.PIN_PATH}"):
            ref = head
            if "?ref=" in argv[1]:
                ref = argv[1].split("?ref=", 1)[1]
            return _pin_file_b64(ref, head)
        if argv[0] == "api" and argv[1].startswith(
            f"repos/{wake.REPO}/contents/{wake.BASELINE_DOC}"
        ):
            return _b64("# outdated baseline fixture\n")
        raise AssertionError(argv)

    return gh


def test_evaluate_happy_path_with_stubbed_github():
    head = "cafebabe" + "0" * 32
    result = wake.evaluate(gh_fn=_happy_gh(head))
    assert result["ready"] is True
    assert result["docs_pr"]["number"] == 99


@pytest.mark.parametrize("branch_kind", ["stable", "per_sha"])
def test_evaluate_matches_docs_pr_on_stable_or_per_sha_branch(branch_kind):
    head = "cafebabe" + "0" * 32
    stable, per_sha = _expected_docs_head_branches(head)
    branch = stable if branch_kind == "stable" else per_sha
    result = wake.evaluate(gh_fn=_happy_gh(head, docs_branch=branch))
    assert result["ready"] is True, result
    assert result["docs_pr"]["number"] == 99


def test_automated_docs_pr_queries_stable_and_per_sha_branches():
    head = "d" * 40
    heads: list[str] = []
    row = {
        "number": 7,
        "isDraft": False,
        "state": "MERGED",
        "createdAt": "2026-12-30T13:00:00Z",
        "body": f"After `{head}`. `{wake.RECORDER_MARKER}`",
    }

    def gh(argv: list[str]):
        heads.append(argv[argv.index("--head") + 1])
        state = argv[argv.index("--state") + 1]
        if argv[argv.index("--head") + 1] == f"chore/lint-baseline-{head[:12]}" and (
            state == "merged"
        ):
            return [row]
        return []

    found = wake._automated_docs_pr(gh_fn=gh, after_merge_at=None, merge_sha=head)
    assert found is row
    assert "chore/lint-baseline" in heads
    assert f"chore/lint-baseline-{head[:12]}" in heads
    assert wake.docs_pr_head_branches(head) == _expected_docs_head_branches(head)


def test_evaluate_rejects_failed_ci():
    head = "deadbeef" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["run", "list"] and wake.CI_WORKFLOW in argv:
            return [{"databaseId": 1, "headSha": head, "conclusion": "failure", "event": "push"}]
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "CI conclusion" in result["reason"]


def test_evaluate_rejects_missing_ci_run_for_merge_head():
    head = "c1c1c1c1" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["run", "list"] and wake.CI_WORKFLOW in argv:
            return []
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "no CI run for merge head" in result["reason"]


def test_evaluate_rejects_failed_gate():
    head = "deadfa11" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["run", "list"] and wake.GATE_WORKFLOW in argv:
            return [{"databaseId": 2, "headSha": head, "conclusion": "failure", "event": "push"}]
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "Gate conclusion" in result["reason"]


def test_evaluate_rejects_missing_gate_run_for_merge_head():
    head = "g4te0000" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["run", "list"] and wake.GATE_WORKFLOW in argv:
            return []
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "no Gate run for merge head" in result["reason"]


@pytest.mark.parametrize("branch_kind", ["stable", "per_sha"])
def test_evaluate_matches_reused_stable_docs_pr_created_before_sync_merge(branch_kind):
    head = "da7e0001" + "0" * 32
    stable, per_sha = _expected_docs_head_branches(head)
    branch = stable if branch_kind == "stable" else per_sha

    result = wake.evaluate(
        gh_fn=_happy_gh(head, docs_branch=branch, docs_created_at="2026-12-29T12:00:00Z")
    )
    if branch_kind == "stable":
        assert result["ready"] is True, result
        assert result["docs_pr"]["number"] == 99
    else:
        assert result["ready"] is False
        assert "does not record sync pins" in result["reason"]


def test_evaluate_rejects_missing_lint_jobs():
    head = "facade00" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["run", "view"]:
            return {"jobs": [{"name": wake.RECORD_JOB, "conclusion": "success"}]}
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "missing jobs" in result["reason"]


def test_evaluate_rejects_unsuccessful_lint_job():
    head = "bad00001" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["run", "view"]:
            return {
                "jobs": [
                    {"name": wake.MEASURE_JOB, "conclusion": "success"},
                    {"name": wake.RECORD_JOB, "conclusion": "failure"},
                ]
            }
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "jobs not success" in result["reason"]


def test_evaluate_ready_with_merged_docs_pr():
    head = "ba5eba11" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["pr", "list"] and "--state" in argv:
            state = argv[argv.index("--state") + 1]
            if state == "merged":
                return [
                    {
                        "number": 77,
                        "title": wake.DOCS_PR_SEARCH,
                        "isDraft": False,
                        "state": "MERGED",
                        "createdAt": "2026-12-30T13:00:00Z",
                        "mergedAt": "2026-12-30T14:00:00Z",
                        "body": f"`{head}` `{wake.RECORDER_MARKER}`",
                    }
                ]
            return []
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is True
    assert result["docs_pr"]["state"] == "MERGED"


def test_evaluate_ready_with_closed_non_draft_docs_pr():
    head = "c105ed00" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["pr", "list"] and "--state" in argv:
            state = argv[argv.index("--state") + 1]
            if state == "closed":
                return [
                    {
                        "number": 88,
                        "title": wake.DOCS_PR_SEARCH,
                        "isDraft": False,
                        "state": "CLOSED",
                        "createdAt": "2026-12-30T13:00:00Z",
                        "body": f"`{head}` `{wake.RECORDER_MARKER}`",
                    }
                ]
            return []
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "no open or merged" in result["reason"]


def test_evaluate_ready_when_recorder_no_op_pins_already_recorded():
    head = "c0ffee00" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["pr", "list"]:
            return []
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/contents/{wake.PIN_PATH}?ref={head}":
            return _b64(SAMPLE_PINS_TEXT)
        if (
            argv[0] == "api"
            and argv[1] == f"repos/{wake.REPO}/contents/{wake.BASELINE_DOC}?ref={head}"
        ):
            # Prior measurement records all nine pins without naming `head` (real ci.yml no-op).
            return _b64(f"## Prior measurement\n\n{SAMPLE_MARKER}\n")
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert result.get("recorder_outcome") == "no_pr_needed"
    assert result.get("docs_pr") is None


def test_evaluate_rejects_missing_docs_pr_when_pins_unrecorded():
    head = "c0ffee01" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["pr", "list"]:
            return []
        if (
            argv[0] == "api"
            and argv[1] == f"repos/{wake.REPO}/contents/{wake.BASELINE_DOC}?ref={head}"
        ):
            # Even naming the SHA does not satisfy the nine-tool marker check.
            return _b64(f"Measured on `{head}`\n<!-- measured-with: ruff=0.0.1 -->\n")
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "does not record sync pins" in result["reason"]


def test_refresh_latches_ready_and_preserves_docs_pr(tmp_path):
    head = "1atch000" + "0" * 32

    def gh_open_then_gone(argv: list[str]):
        if argv[:2] == ["pr", "list"] and "--state" in argv:
            return []
        return _happy_gh(head)(argv)

    first = wake.evaluate(gh_fn=_happy_gh(head))
    assert first["ready"] is True
    wake.write_state(first, state_dir=tmp_path)

    second = wake.refresh(gh_fn=gh_open_then_gone, state_dir=tmp_path)
    assert second["ready"] is True
    assert second.get("reason") == "evidence latched"
    assert second["docs_pr"]["number"] == 99


def test_refresh_does_not_latch_when_recorder_pr_closes(tmp_path):
    head = "c105ed00" + "0" * 32
    first = wake.evaluate(gh_fn=_happy_gh(head))
    assert first["ready"] is True
    wake.write_state(first, state_dir=tmp_path)

    def gh_closed(argv: list[str]):
        if argv[:2] == ["pr", "list"] and "--head" in argv:
            assert argv[argv.index("--head") + 1] in _expected_docs_head_branches(head)
            if argv[argv.index("--state") + 1] == "closed":
                return [
                    {
                        **first["docs_pr"],
                        "state": "CLOSED",
                        "createdAt": "2026-12-30T13:00:00Z",
                        "body": f"`{head}` `{wake.RECORDER_MARKER}`",
                        "mergedAt": None,
                    }
                ]
            return []
        return _happy_gh(head)(argv)

    result = wake.refresh(gh_fn=gh_closed, state_dir=tmp_path)
    assert result["ready"] is False
    assert result["reason"] != "evidence latched"
    assert result["recorder_outcome"] == "pr_closed"


def test_evaluate_rejects_draft_docs_pr():
    head = "0badcafe" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["pr", "list"] and "--state" in argv:
            state = argv[argv.index("--state") + 1]
            if state != "open":
                return []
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
    assert "non-draft automated" in result["reason"]


def test_evaluate_rejects_closed_draft_docs_pr():
    head = "0badc105" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["pr", "list"] and "--state" in argv:
            state = argv[argv.index("--state") + 1]
            if state == "closed":
                return [
                    {
                        "number": 13,
                        "title": wake.DOCS_PR_SEARCH,
                        "isDraft": True,
                        "state": "CLOSED",
                        "createdAt": "2026-12-30T13:00:00Z",
                        "body": f"`{head}` `{wake.RECORDER_MARKER}`",
                    }
                ]
            return []
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False


@pytest.mark.parametrize(
    ("docs_created_at", "manual_merged_at", "veto"),
    [
        ("2026-12-30T13:00:00Z", "2026-12-30T12:30:00Z", True),
        ("2026-12-30T13:00:00Z", "2026-12-30T13:10:00Z", False),
        ("2026-12-29T12:00:00Z", "2026-12-30T12:30:00Z", True),
        ("2026-12-29T12:00:00Z", "2026-12-30T13:16:00Z", False),
    ],
)
def test_evaluate_rejects_manual_baseline_pr_in_interval(docs_created_at, manual_merged_at, veto):
    head = "feedface" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["pr", "list"] and "merged" in argv and "--head" not in argv:
            return [
                {
                    "number": 50,
                    "title": "docs: refresh recorded measurements",
                    "body": "manual baseline refresh",
                    "mergedAt": manual_merged_at,
                }
            ]
        if argv[:2] == ["pr", "view"]:
            return {"files": [{"path": wake.BASELINE_DOC}]}
        return _happy_gh(head, docs_created_at=docs_created_at)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is not veto, result
    assert result.get("manual_baseline_pr") == (50 if veto else None)


def test_state_path_honors_empty_orch_state_dir(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ORCH_STATE_DIR", "")
    assert wake.state_path() == home / ".codex" / "orchestrator" / wake.STATE_REL


def test_first_pin_merge_idle_uses_two_api_calls():
    calls: list[list[str]] = []

    def gh(argv: list[str]):
        calls.append(argv)
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [{"sha": "ebfba022" + "0" * 32}]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "behind"}
        raise AssertionError(argv)

    assert wake.first_pin_merge_after(gh_fn=gh) is None
    assert len(calls) == 2


def test_first_pin_merge_selects_merge_commit_over_side_branch():
    unrelated = "11110000" + "0" * 32
    branch_commit = "22220000" + "0" * 32
    merge_commit = "33330000" + "0" * 32

    def gh(argv: list[str]):
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [
                {
                    "sha": branch_commit,
                    "commit": {"committer": {"date": "2026-12-30T11:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                }
            ]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            # GitHub commits?sha=main returns reachable commits including the side branch.
            return [
                {
                    "sha": merge_commit,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": unrelated}, {"sha": branch_commit}],
                },
                {
                    "sha": unrelated,
                    "commit": {"committer": {"date": "2026-12-30T11:30:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                },
                {
                    "sha": branch_commit,
                    "commit": {"committer": {"date": "2026-12-30T11:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                },
            ]
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{branch_commit}":
            return {"files": [{"filename": wake.PIN_PATH}], "parents": [{"sha": ANCHOR}]}
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{merge_commit}":
            return {
                "files": [{"filename": wake.PIN_PATH}],
                "parents": [{"sha": unrelated}, {"sha": branch_commit}],
            }
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/contents/{wake.PIN_PATH}"):
            ref = argv[1].split("?ref=", 1)[1]
            if ref in {merge_commit, branch_commit}:
                return _b64(SAMPLE_PINS_TEXT)
            return _b64(PARENT_PINS_TEXT)
        if (pulls := _maybe_merged_pr_pulls(argv)) is not None:
            return pulls
        raise AssertionError(argv)

    found = wake.first_pin_merge_after(gh_fn=gh)
    assert found is not None
    assert found["merge_sha"] == merge_commit


def test_first_pin_merge_when_pin_change_reverted_later():
    revert_head = "eeee0000" + "0" * 32
    pin_merge = "cccc0000" + "0" * 32

    def gh(argv: list[str]):
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [
                {"sha": revert_head, "commit": {"committer": {"date": "2026-12-31T00:00:00Z"}}},
                {"sha": pin_merge, "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}}},
            ]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [
                {
                    "sha": revert_head,
                    "commit": {"committer": {"date": "2026-12-31T00:00:00Z"}},
                    "parents": [{"sha": pin_merge}],
                },
                {
                    "sha": pin_merge,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                },
            ]
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{revert_head}":
            return {"parents": [{"sha": pin_merge}], "files": []}
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{pin_merge}":
            return {"parents": [{"sha": ANCHOR}], "files": [{"filename": wake.PIN_PATH}]}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/contents/{wake.PIN_PATH}"):
            ref = pin_merge
            if "?ref=" in argv[1]:
                ref = argv[1].split("?ref=", 1)[1]
            return _pin_file_b64(ref, pin_merge)
        if (pulls := _maybe_merged_pr_pulls(argv)) is not None:
            return pulls
        raise AssertionError(argv)

    found = wake.first_pin_merge_after(gh_fn=gh)
    assert found is not None
    assert found["merge_sha"] == pin_merge


def test_first_pin_merge_ignores_comment_only_autofix_touch():
    # Mirrors main @ 3b4b22f25267 (Dec 2026): path touch with identical REQUIRED_PIN_KEYS values.
    comment_only = "3b4b22f2" + "0" * 32

    def gh(argv: list[str]):
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [
                {
                    "sha": comment_only,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                }
            ]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [
                {
                    "sha": comment_only,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                },
                {
                    "sha": ANCHOR,
                    "commit": {"committer": {"date": "2026-12-24T12:00:00Z"}},
                    "parents": [],
                },
            ]
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{comment_only}":
            return {"files": [{"filename": wake.PIN_PATH}], "parents": [{"sha": ANCHOR}]}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/contents/{wake.PIN_PATH}"):
            return _b64(SAMPLE_PINS_TEXT)
        raise AssertionError(argv)

    assert wake.first_pin_merge_after(gh_fn=gh) is None


def test_evaluate_not_ready_for_comment_only_main_pin_touch():
    """Issue #2072 task 1 precondition: comment-only sync on main is not a qualifying merge."""

    comment_only = "3b4b22f2" + "0" * 32

    def gh(argv: list[str]):
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [
                {
                    "sha": comment_only,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                }
            ]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [
                {
                    "sha": comment_only,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                },
                {
                    "sha": ANCHOR,
                    "commit": {"committer": {"date": "2026-12-24T12:00:00Z"}},
                    "parents": [],
                },
            ]
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{comment_only}":
            return {"files": [{"filename": wake.PIN_PATH}], "parents": [{"sha": ANCHOR}]}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/contents/{wake.PIN_PATH}"):
            return _b64(SAMPLE_PINS_TEXT)
        raise AssertionError(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert wake.PIN_PATH in result["reason"]
    assert wake.AFTER_MERGE_SHA in result["reason"]


def test_first_pin_merge_ignores_comment_only_first_parent_merge():
    """Mirrors main @ 5c39df526a9e: sync merge commit touches PIN_PATH but pins are unchanged."""
    unrelated = "1a6c1849" + "0" * 32
    side_branch = "3b4b22f2" + "0" * 32
    merge_commit = "5c39df52" + "0" * 32

    def gh(argv: list[str]):
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [
                {
                    "sha": merge_commit,
                    "commit": {"committer": {"date": "2026-12-29T07:23:11Z"}},
                    "parents": [{"sha": unrelated}, {"sha": side_branch}],
                }
            ]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [
                {
                    "sha": merge_commit,
                    "commit": {"committer": {"date": "2026-12-29T07:23:11Z"}},
                    "parents": [{"sha": unrelated}, {"sha": side_branch}],
                },
                {
                    "sha": unrelated,
                    "commit": {"committer": {"date": "2026-12-29T07:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                },
                {
                    "sha": ANCHOR,
                    "commit": {"committer": {"date": "2026-12-24T12:00:00Z"}},
                    "parents": [],
                },
            ]
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{merge_commit}":
            return {
                "files": [{"filename": wake.PIN_PATH}],
                "parents": [{"sha": unrelated}, {"sha": side_branch}],
            }
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/contents/{wake.PIN_PATH}"):
            return _b64(SAMPLE_PINS_TEXT)
        raise AssertionError(argv)

    assert wake.first_pin_merge_after(gh_fn=gh) is None


def test_first_pin_merge_skips_chain_commit_when_compare_not_ahead():
    head = "aaaabbbb" + "0" * 32

    def gh(argv: list[str]):
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [
                {
                    "sha": head,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                }
            ]
        if argv[0] == "api" and "/compare/" in argv[1]:
            if f"...{head}" in argv[1]:
                return {"status": "ahead"}
            return {"status": "behind"}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [
                {
                    "sha": head,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                },
                {
                    "sha": ANCHOR,
                    "commit": {"committer": {"date": "2026-12-24T12:00:00Z"}},
                    "parents": [],
                },
            ]
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{head}":
            return {"files": [{"filename": wake.PIN_PATH}], "parents": [{"sha": ANCHOR}]}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/contents/{wake.PIN_PATH}"):
            return _pin_file_b64(head, head)
        raise AssertionError(argv)

    assert wake.first_pin_merge_after(gh_fn=gh) is None


def test_read_previous_state_warns_on_bad_json(tmp_path, capsys):
    path = wake.state_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    assert wake._read_previous_state(tmp_path) is None
    err = capsys.readouterr().err
    assert "unreadable state" in err


def test_read_previous_state_warns_on_read_failure(tmp_path, capsys, monkeypatch):
    path = wake.state_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text('{"ready": true}', encoding="utf-8")
    real_read_text = Path.read_text

    def read_text(self, *args, **kwargs):
        if self == path:
            raise OSError(13, "Permission denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert wake._read_previous_state(tmp_path) is None
    assert "unreadable state" in capsys.readouterr().err


def test_refresh_writes_state_json(tmp_path):
    evaluation = {"ready": False, "reason": "fixture", "evaluated_at": 1}
    wake.write_state(evaluation, state_dir=tmp_path)
    path = tmp_path / wake.STATE_REL
    assert json.loads(path.read_text(encoding="utf-8"))["reason"] == "fixture"

    merged = wake.refresh(gh_fn=lambda _a: [], state_dir=tmp_path)
    assert merged["ready"] is False
    assert json.loads(path.read_text(encoding="utf-8"))["ready"] is False


def test_gh_json_rejects_non_object_responses():
    with pytest.raises(RuntimeError, match="gh unreadable"):
        wake._gh_json(["pr", "list"], gh_fn=lambda _argv: "not-json")


def test_run_for_head_returns_none_when_run_list_is_not_a_list():
    assert (
        wake._run_for_head(wake.CI_WORKFLOW, "a" * 40, gh_fn=lambda _argv: {"unexpected": True})
        is None
    )


def test_run_for_head_gate_does_not_require_push_event():
    head = "abcd0000" + "0" * 32

    def gh(argv: list[str]):
        if wake.GATE_WORKFLOW in argv:
            return [
                {
                    "databaseId": 3,
                    "headSha": head,
                    "conclusion": "success",
                    "event": "workflow_dispatch",
                }
            ]
        raise AssertionError(argv)

    run = wake._run_for_head(wake.GATE_WORKFLOW, head, gh_fn=gh)
    assert run is not None and run["databaseId"] == 3


def test_lint_baseline_jobs_unreadable():
    ok, note, _ = wake._lint_baseline_jobs_ok(1, gh_fn=lambda _argv: {"status": "completed"})
    assert ok is False
    assert note == "ci jobs unreadable"


def test_doc_matches_pins_requires_nine_tools_and_matching_versions():
    pins = {key: "1.2.3" for key in wake.REQUIRED_PIN_KEYS}
    marker = "<!-- measured-with: " + " ".join(f"{t}=1.2.3" for t in wake.REQUIRED_TOOLS) + " -->"
    assert wake._doc_matches_pins(f"# doc\n{marker}\n", pins) is True
    assert wake._doc_matches_pins("", pins) is False
    # deliberate-break: use "black=1.2.3" only; pytest should fail until restored
    short_marker = "<!-- measured-with: black=1.2.3 ruff=1.2.3 -->"
    assert wake._doc_matches_pins(short_marker, pins) is False
    wrong = marker.replace("black=1.2.3", "black=9.9.9")
    assert wake._doc_matches_pins(wrong, pins) is False


def test_docs_pr_matches_merge_rejects_bad_state_and_missing_evidence():
    merge_at = "2026-12-30T12:00:00Z"
    head = "a" * 40
    base = {
        "isDraft": False,
        "state": "OPEN",
        "createdAt": "2026-12-30T13:00:00Z",
        "body": f"`{head}` `{wake.RECORDER_MARKER}`",
    }
    assert wake._docs_pr_matches_merge(base, after_merge_at=merge_at, merge_sha=head) is True
    assert (
        wake._docs_pr_matches_merge(
            {**base, "state": "CLOSED"}, after_merge_at=merge_at, merge_sha=head
        )
        is False
    )
    assert (
        wake._docs_pr_matches_merge(
            {**base, "state": "DRAFT"}, after_merge_at=merge_at, merge_sha=head
        )
        is False
    )
    assert (
        wake._docs_pr_matches_merge(
            {**base, "body": f"`{head}` only marker missing"},
            after_merge_at=merge_at,
            merge_sha=head,
        )
        is False
    )


@pytest.mark.parametrize(
    ("state", "terminal_field"), [("MERGED", "mergedAt"), ("CLOSED", "closedAt")]
)
def test_reused_stable_docs_pr_requires_terminal_event_after_sync_merge(state, terminal_field):
    head = "a" * 40
    row = {
        "isDraft": False,
        "state": state,
        "createdAt": "2026-12-29T12:00:00Z",
        "body": f"`{head}` `{wake.RECORDER_MARKER}`",
    }
    for terminal_at, matches in [("2026-12-29T13:00:00Z", False), ("2026-12-30T13:00:00Z", True)]:
        assert (
            wake._docs_pr_matches_merge(
                {**row, terminal_field: terminal_at},
                after_merge_at="2026-12-30T12:00:00Z",
                merge_sha=head,
                states=(state,),
                head_branch=wake.STABLE_DOCS_BRANCH,
            )
            is matches
        )


def test_automated_docs_pr_skips_non_list_responses():
    head = "b" * 40

    def gh(_argv: list[str]):
        return {"not": "a list"}

    assert wake._automated_docs_pr(gh_fn=gh, after_merge_at=None, merge_sha=head) is None


def test_manual_baseline_pr_between_requires_window():
    assert (
        wake._manual_baseline_pr_between(gh_fn=lambda _a: [], merge_at=None, docs_created_at="x")
        is None
    )


def test_manual_baseline_pr_between_finds_baseline_only_merge():
    merge_at = "2026-12-30T12:00:00Z"
    docs_at = "2026-12-30T14:00:00Z"

    def gh(argv: list[str]):
        if argv[:2] == ["pr", "list"]:
            return [
                {
                    "number": 55,
                    "title": "docs: refresh recorded measurements",
                    "body": "manual",
                    "mergedAt": "2026-12-30T13:00:00Z",
                }
            ]
        if argv[:2] == ["pr", "view"]:
            return {"files": [{"path": wake.BASELINE_DOC}]}
        raise AssertionError(argv)

    found = wake._manual_baseline_pr_between(gh_fn=gh, merge_at=merge_at, docs_created_at=docs_at)
    assert found is not None and found["number"] == 55


def test_refresh_does_not_latch_when_sync_merge_changes(tmp_path):
    head_a = "a" * 40
    head_b = "b" * 40
    wake.write_state(
        {
            "ready": True,
            "evaluated_at": 1,
            "sync_merge": {"merge_sha": head_a},
            "docs_pr": {"number": 1},
        },
        state_dir=tmp_path,
    )

    def gh(argv: list[str]):
        if argv[:2] == ["run", "list"] and wake.CI_WORKFLOW in argv:
            return [{"databaseId": 1, "headSha": head_b, "conclusion": "failure", "event": "push"}]
        return _happy_gh(head_b)(argv)

    result = wake.refresh(gh_fn=gh, state_dir=tmp_path)
    assert result["ready"] is False
    assert result.get("sync_merge", {}).get("merge_sha") == head_b
    assert result.get("reason") != "evidence latched"


def test_read_previous_state_missing_returns_none(tmp_path):
    assert wake._read_previous_state(tmp_path) is None


def test_cadence_registry_step_matches_wake_artifact():
    row = cadence_registry.STEP_BY_KEY["dev-tool-lint-baseline-wake"]
    assert row["artifact"] == wake.STATE_REL


def test_orchestrate_invokes_wake_module_once():
    text = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    needle = "dev_tool_lint_baseline_wake.py"
    assert text.count(needle) == 1, f"expected exactly one tick invocation of {needle}"


def test_module_selftest_subprocess():
    proc = subprocess.run(
        [sys.executable, str(paths.MODULE_DIR / "dev_tool_lint_baseline_wake.py"), "--selftest"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "selftest ok" in proc.stdout


def test_main_evaluate_only_skips_state_file(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(
        wake,
        "evaluate",
        lambda **kw: {"ready": False, "reason": "fixture", "evaluated_at": 1},
    )
    assert wake.main(["--evaluate-only"]) == 0
    assert not wake.state_path(tmp_path).exists()


def test_main_refresh_persists_state(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(
        wake,
        "evaluate",
        lambda **kw: {"ready": False, "reason": "fixture", "evaluated_at": 1},
    )
    assert wake.main([]) == 0
    assert json.loads(wake.state_path(tmp_path).read_text(encoding="utf-8"))["reason"] == "fixture"


def test_selftest_inline_covers_module_fixtures():
    wake._selftest()


def test_default_gh_json_parses_success_and_raises_on_failure(monkeypatch):
    def ok(*_a, **_k):
        return subprocess.CompletedProcess([], 0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(wake.subprocess, "run", ok)
    assert wake.default_gh_json(["api", "x"]) == {"ok": True}

    def fail(*_a, **_k):
        return subprocess.CompletedProcess([], 1, stdout="", stderr="token missing")

    monkeypatch.setattr(wake.subprocess, "run", fail)
    with pytest.raises(RuntimeError, match="token missing"):
        wake.default_gh_json(["api", "x"])


def test_default_gh_json_maps_github_token_to_gh_token(monkeypatch):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-token")
    seen: dict[str, str] = {}

    def capture(*_cmd, env=None, **_kw):
        seen.update(env or {})
        return subprocess.CompletedProcess([], 0, stdout="null", stderr="")

    monkeypatch.setattr(wake.subprocess, "run", capture)
    wake.default_gh_json(["api", "x"])
    assert seen.get("GH_TOKEN") == "fixture-token"


def test_first_pin_merge_after_accepts_diverged_compare_status():
    head = "diverg01" + "0" * 32

    def gh(argv: list[str]):
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [
                {
                    "sha": head,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                }
            ]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "diverged"}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [
                {
                    "sha": head,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                },
                {
                    "sha": ANCHOR,
                    "commit": {"committer": {"date": "2026-12-24T12:00:00Z"}},
                    "parents": [],
                },
            ]
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{head}":
            return {"files": [{"filename": wake.PIN_PATH}], "parents": [{"sha": ANCHOR}]}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/contents/{wake.PIN_PATH}"):
            ref = head
            if "?ref=" in argv[1]:
                ref = argv[1].split("?ref=", 1)[1]
            return _pin_file_b64(ref, head)
        if (pulls := _maybe_merged_pr_pulls(argv)) is not None:
            return pulls
        raise AssertionError(argv)

    found = wake.first_pin_merge_after(gh_fn=gh)
    assert found is not None and found["merge_sha"] == head


def test_first_pin_merge_returns_none_when_pin_path_has_no_commits():
    assert wake.first_pin_merge_after(gh_fn=lambda _a: []) is None


def test_first_pin_merge_returns_none_when_latest_pin_is_still_anchor():
    head_at_anchor = wake.AFTER_MERGE_SHA + "0" * 32

    def gh(argv: list[str]):
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [{"sha": head_at_anchor}]
        raise AssertionError(argv)

    assert wake.first_pin_merge_after(gh_fn=gh) is None


def test_commit_touches_pin_false_when_detail_has_no_files_list():
    detail = {"files": None}
    assert wake._commit_touches_pin("a" * 40, gh_fn=lambda _a: detail) is False


def test_pin_values_changed_false_without_parent_sha():
    assert wake._pin_values_changed("c" * 40, gh_fn=lambda _a: {"parents": [{}]}) is False


def test_pin_values_changed_false_when_parents_not_a_list():
    assert wake._pin_values_changed("c" * 40, gh_fn=lambda _a: {"parents": "n/a"}) is False


def test_first_pin_merge_retries_full_walk_when_anchor_bounded_walk_empty():
    head = "cafebabe" + "0" * 32
    main_fetches = 0

    def gh(argv: list[str]):
        nonlocal main_fetches
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [{"sha": head, "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}}}]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            sha = argv[1].split("sha=", 1)[1].split("&", 1)[0]
            if sha == "main":
                main_fetches += 1
                if main_fetches == 1:
                    return []
                return [
                    {
                        "sha": head,
                        "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                        "parents": [{"sha": ANCHOR}],
                    }
                ]
            return []
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{head}":
            return {"files": [{"filename": wake.PIN_PATH}], "parents": [{"sha": ANCHOR}]}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/contents/{wake.PIN_PATH}"):
            ref = argv[1].split("?ref=", 1)[1]
            return _pin_file_b64(ref, head)
        if (pulls := _maybe_merged_pr_pulls(argv)) is not None:
            return pulls
        raise AssertionError(argv)

    found = wake.first_pin_merge_after(gh_fn=gh)
    assert found is not None and found["merge_sha"] == head
    assert main_fetches == 2


def test_first_pin_merge_walks_chain_when_first_parent_list_empty():
    head = "feed0000" + "0" * 32

    def gh(argv: list[str]):
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [{"sha": head, "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}}}]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            sha = argv[1].split("sha=", 1)[1].split("&", 1)[0]
            if sha == "main":
                return [
                    {
                        "sha": head,
                        "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                        "parents": [{"sha": ANCHOR}],
                    }
                ]
            return []
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{head}":
            return {"files": [{"filename": wake.PIN_PATH}], "parents": [{"sha": ANCHOR}]}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/contents/{wake.PIN_PATH}"):
            ref = argv[1].split("?ref=", 1)[1]
            return _pin_file_b64(ref, head)
        if (pulls := _maybe_merged_pr_pulls(argv)) is not None:
            return pulls
        raise AssertionError(argv)

    found = wake.first_pin_merge_after(gh_fn=gh)
    assert found is not None and found["merge_sha"] == head


def test_walk_first_parent_chain_stops_on_empty_page():
    assert wake._walk_first_parent_chain(gh_fn=lambda _a: []) == []


def test_walk_first_parent_chain_breaks_on_cycle():
    a, b = "aaa" + "0" * 37, "bbb" + "0" * 37

    def gh(argv: list[str]):
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [
                {"sha": a, "parents": [{"sha": b}]},
                {"sha": b, "parents": [{"sha": a}]},
            ]
        raise AssertionError(argv)

    chain = wake._walk_first_parent_chain(gh_fn=gh)
    assert {row["sha"] for row in chain} == {a, b}


def test_repo_file_at_ref_returns_empty_on_bad_payload():
    assert wake._repo_file_at_ref(wake.PIN_PATH, "a" * 40, gh_fn=lambda _a: []) == ""
    assert wake._repo_file_at_ref(wake.PIN_PATH, "a" * 40, gh_fn=lambda _a: {"content": 1}) == ""


def test_parse_pins_skips_comments_and_blank_lines():
    text = "# comment\n\nBLACK_VERSION=1.0.0\n"
    assert wake._parse_pins(text)["BLACK_VERSION"] == "1.0.0"


def test_recorder_noop_false_when_pins_unreadable():
    assert wake._recorder_noop_verified("a" * 40, gh_fn=lambda _a: {"content": ""}) is False


def test_manual_baseline_pr_between_ignores_non_list_merged():
    assert (
        wake._manual_baseline_pr_between(
            gh_fn=lambda _a: {"not": "a list"},
            merge_at="2026-01-01T00:00:00Z",
            docs_created_at="2026-01-02T00:00:00Z",
        )
        is None
    )


def test_manual_baseline_pr_between_skips_recorder_marked_bodies():
    merge_at = "2026-12-30T12:00:00Z"
    docs_at = "2026-12-30T14:00:00Z"

    def gh(argv: list[str]):
        if argv[:2] == ["pr", "list"]:
            return [
                {
                    "number": 1,
                    "title": "docs",
                    "body": wake.RECORDER_MARKER,
                    "mergedAt": "2026-12-30T13:00:00Z",
                }
            ]
        raise AssertionError(argv)

    assert (
        wake._manual_baseline_pr_between(gh_fn=gh, merge_at=merge_at, docs_created_at=docs_at)
        is None
    )


def test_manual_baseline_pr_between_raises_on_unreadable_file_lists():
    merge_at = "2026-12-30T12:00:00Z"
    docs_at = "2026-12-30T14:00:00Z"

    def gh(argv: list[str]):
        if argv[:2] == ["pr", "list"]:
            return [
                {
                    "number": 2,
                    "title": "docs",
                    "body": "manual",
                    "mergedAt": "2026-12-30T13:00:00Z",
                }
            ]
        if argv[:2] == ["pr", "view"]:
            return {"files": "not a list"}
        raise AssertionError(argv)

    with pytest.raises(RuntimeError, match="pr files unreadable"):
        wake._manual_baseline_pr_between(gh_fn=gh, merge_at=merge_at, docs_created_at=docs_at)


def test_evaluate_fails_closed_when_manual_pr_files_unreadable():
    head = "badfiles" + "0" * 32

    def gh(argv: list[str]):
        if argv[:2] == ["pr", "list"] and "merged" in argv and "--head" not in argv:
            return [
                {
                    "number": 77,
                    "title": "docs: manual",
                    "body": "manual",
                    "mergedAt": "2026-12-30T12:30:00Z",
                }
            ]
        if argv[:2] == ["pr", "view"]:
            return {"files": None}
        return _happy_gh(head)(argv)

    result = wake.evaluate(gh_fn=gh)
    assert result["ready"] is False
    assert "pr files unreadable" in result["reason"]


def test_refresh_does_not_latch_when_manual_pr_files_unreadable(tmp_path):
    head = "badfiles" + "0" * 32
    first = wake.evaluate(gh_fn=_happy_gh(head))
    assert first["ready"] is True
    wake.write_state(first, state_dir=tmp_path)

    def gh_unreadable(argv: list[str]):
        if argv[:2] == ["pr", "list"] and "merged" in argv and "--head" not in argv:
            return [
                {
                    "number": 77,
                    "title": "docs: manual",
                    "body": "manual",
                    "mergedAt": "2026-12-30T12:30:00Z",
                }
            ]
        if argv[:2] == ["pr", "view"]:
            return {"files": None}
        return _happy_gh(head)(argv)

    result = wake.refresh(gh_fn=gh_unreadable, state_dir=tmp_path)
    assert result["ready"] is False
    assert result["reason"] != "evidence latched"
    assert "pr files unreadable" in result["reason"]


def test_first_pin_merge_comment_only_fast_exit_without_main_walk():
    comment_only = "3b4b22f2" + "0" * 32
    calls: list[list[str]] = []

    def gh(argv: list[str]):
        calls.append(argv)
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [
                {
                    "sha": comment_only,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                }
            ]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{comment_only}":
            return {"files": [{"filename": wake.PIN_PATH}], "parents": [{"sha": ANCHOR}]}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/contents/{wake.PIN_PATH}"):
            return _b64(SAMPLE_PINS_TEXT)
        raise AssertionError(argv)

    assert wake.first_pin_merge_after(gh_fn=gh) is None
    assert len(calls) <= 5
    assert not any(
        c[0] == "api"
        and c[1].startswith(f"repos/{wake.REPO}/commits?")
        and f"path={wake.PIN_PATH}" not in c[1]
        for c in calls
    )


def test_first_pin_merge_rejects_direct_push_without_merged_pr():
    head = "direct00" + "0" * 32
    pulls_checked: list[str] = []

    def gh(argv: list[str]):
        if argv[0] == "api" and f"path={wake.PIN_PATH}" in argv[1]:
            return [
                {
                    "sha": head,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                }
            ]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/commits?"):
            return [
                {
                    "sha": head,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": ANCHOR}],
                },
                {"sha": ANCHOR, "parents": []},
            ]
        if argv[0] == "api" and argv[1] == f"repos/{wake.REPO}/commits/{head}":
            return {"files": [{"filename": wake.PIN_PATH}], "parents": [{"sha": ANCHOR}]}
        if argv[0] == "api" and argv[1].endswith(f"/commits/{head}/pulls"):
            pulls_checked.append(head)
            return []
        if argv[0] == "api" and argv[1].startswith(f"repos/{wake.REPO}/contents/{wake.PIN_PATH}"):
            ref = argv[1].split("?ref=", 1)[1]
            return _pin_file_b64(ref, head)
        raise AssertionError(argv)

    assert wake.first_pin_merge_after(gh_fn=gh) is None
    assert pulls_checked == [head]


def test_commit_is_merged_pr_on_main_validates_merged_at_and_base_ref():
    head = "prcheck0" + "0" * 32
    assert wake._commit_is_merged_pr_on_main(head, gh_fn=lambda _a: []) is False
    assert (
        wake._commit_is_merged_pr_on_main(
            head, gh_fn=lambda _a: [{"merged_at": None, "base": {"ref": "main"}}]
        )
        is False
    )
    assert (
        wake._commit_is_merged_pr_on_main(
            head,
            gh_fn=lambda _a: [{"merged_at": "2026-12-30T12:00:00Z", "base": {"ref": "release"}}],
        )
        is False
    )
    assert (
        wake._commit_is_merged_pr_on_main(
            head,
            gh_fn=lambda _a: [{"merged_at": "2026-12-30T12:00:00Z", "base": {"ref": "main"}}],
        )
        is True
    )


def test_patch_changes_required_pin_values_handles_comments_and_bumps():
    assert wake._patch_changes_required_pin_values("@@ -1 +1,2 @@\n+# comment only\n") is False
    assert (
        wake._patch_changes_required_pin_values(
            "@@ -1 +1 @@\n-RUFF_VERSION=0.14.0\n+RUFF_VERSION=0.14.0\n"
        )
        is False
    )
    assert (
        wake._patch_changes_required_pin_values("@@ -1 +1 @@\n-UNRELATED_KEY=1\n+UNRELATED_KEY=2\n")
        is False
    )
    assert (
        wake._patch_changes_required_pin_values(
            "@@ -1 +1 @@\n-RUFF_VERSION=0.14.0\n+RUFF_VERSION=0.15.0\n"
        )
        is True
    )


def test_manual_baseline_pr_between_passes_base_main():
    seen: list[list[str]] = []

    def gh(argv: list[str]):
        seen.append(argv)
        return []

    assert (
        wake._manual_baseline_pr_between(
            gh_fn=gh,
            merge_at="2026-12-30T12:00:00Z",
            docs_created_at="2026-12-30T14:00:00Z",
        )
        is None
    )
    assert len(seen) == 1
    assert "--base" in seen[0]
    assert seen[0][seen[0].index("--base") + 1] == "main"


def test_refresh_does_not_latch_when_manual_baseline_disqualifier(tmp_path):
    head = "1atch001" + "0" * 32
    wake.write_state(
        {
            "ready": True,
            "evaluated_at": 1,
            "sync_merge": {"merge_sha": head},
            "docs_pr": {"number": 1},
        },
        state_dir=tmp_path,
    )

    def gh(argv: list[str]):
        if argv[:2] == ["pr", "list"] and "merged" in argv and "--head" not in argv:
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

    result = wake.refresh(gh_fn=gh, state_dir=tmp_path)
    assert result["ready"] is False
    assert result.get("reason") != "evidence latched"
    assert result.get("manual_baseline_pr") == 50


def test_refresh_does_not_latch_on_failed_ci_gate_jobs_or_recorder_noop(tmp_path):
    head = "1atch002" + "0" * 32
    prev_ready = {
        "ready": True,
        "evaluated_at": 1,
        "sync_merge": {"merge_sha": head},
        "docs_pr": {"number": 99, "state": "OPEN"},
    }

    # Failed CI
    wake.write_state(prev_ready, state_dir=tmp_path)

    def gh_bad_ci(argv: list[str]):
        if argv[:2] == ["run", "list"] and wake.CI_WORKFLOW in argv:
            return [{"databaseId": 42, "headSha": head, "conclusion": "failure", "event": "push"}]
        return _happy_gh(head)(argv)

    res_ci = wake.refresh(gh_fn=gh_bad_ci, state_dir=tmp_path)
    assert res_ci["ready"] is False
    assert res_ci.get("reason") != "evidence latched"

    # Failed Gate
    wake.write_state(prev_ready, state_dir=tmp_path)

    def gh_bad_gate(argv: list[str]):
        if argv[:2] == ["run", "list"] and wake.GATE_WORKFLOW in argv:
            return [{"databaseId": 43, "headSha": head, "conclusion": "failure", "event": "push"}]
        return _happy_gh(head)(argv)

    res_gate = wake.refresh(gh_fn=gh_bad_gate, state_dir=tmp_path)
    assert res_gate["ready"] is False
    assert res_gate.get("reason") != "evidence latched"

    # Failed lint-baseline job
    wake.write_state(prev_ready, state_dir=tmp_path)

    def gh_bad_job(argv: list[str]):
        if argv[:2] == ["run", "view"]:
            return {
                "jobs": [
                    {"name": wake.MEASURE_JOB, "conclusion": "success"},
                    {"name": wake.RECORD_JOB, "conclusion": "failure"},
                ]
            }
        return _happy_gh(head)(argv)

    res_job = wake.refresh(gh_fn=gh_bad_job, state_dir=tmp_path)
    assert res_job["ready"] is False
    assert res_job.get("reason") != "evidence latched"

    # Recorder no-op (including stale prior ready state from #2237)
    wake.write_state(
        {
            "ready": True,
            "evaluated_at": 1,
            "sync_merge": {"merge_sha": head},
            "recorder_outcome": "no_pr_needed",
        },
        state_dir=tmp_path,
    )

    def gh_noop(argv: list[str]):
        if argv[:2] == ["pr", "list"]:
            return []
        if (
            argv[0] == "api"
            and argv[1] == f"repos/{wake.REPO}/contents/{wake.BASELINE_DOC}?ref={head}"
        ):
            return _b64(f"## Prior measurement\n\n{SAMPLE_MARKER}\n")
        return _happy_gh(head)(argv)

    res_noop = wake.refresh(gh_fn=gh_noop, state_dir=tmp_path)
    assert res_noop["ready"] is False
    assert res_noop.get("recorder_outcome") == "no_pr_needed"
    assert res_noop.get("reason") != "evidence latched"
    assert "already records sync pins" in res_noop["reason"]


def test_read_previous_state_ignores_non_object_json(tmp_path):
    path = wake.state_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("[1, 2]", encoding="utf-8")
    assert wake._read_previous_state(tmp_path) is None
