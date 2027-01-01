import json
from subprocess import CompletedProcess

import replay_trial as rt

AT = "2026-12-10T11:04:00Z"


def test_pr_only_replay_uses_the_frozen_body(monkeypatch, tmp_path):
    old_body = "Rebuild the index before reading it.\n- [ ] Add a regression"
    late_command = "pytest tests/test_index.py::test_added_after_stall"
    late_body = (
        "Repaired after the stall.\n## Acceptance Criteria\n"
        f"- [x] Add a regression\n- [x] `{late_command}` passes"
    )
    pr = {
        "number": 1610,
        "title": "Index repair",
        "body": late_body,
        "createdAt": "2026-12-10T10:00:00Z",
        "userContentEdits": {
            "nodes": [
                {"editedAt": "2026-12-10T10:00:00Z", "diff": old_body},
                {"editedAt": "2026-12-10T12:00:00Z", "diff": late_body},
            ]
        },
        "merged": True,
        "mergeCommit": {"oid": "merge"},
        "labels": {"nodes": []},
        "timelineItems": {"nodes": [], "pageInfo": {"hasNextPage": False}},
        "files": {"nodes": [{"path": "tests/test_index.py"}]},
        "commits": {
            "nodes": [
                {"commit": {"oid": "head", "committedDate": "2026-12-10T10:30:00Z"}},
                {"commit": {"oid": "fix", "committedDate": "2026-12-10T12:00:00Z"}},
            ]
        },
        "closingIssuesReferences": {"nodes": []},
        "comments": {"nodes": []},
        "reviews": {"nodes": []},
    }

    live_reads = []

    def github(argv, **kwargs):
        if argv[2] == "repos/o/r/issues/1610":
            live_reads.append(argv[2])
            response = {"number": 1610, "title": pr["title"], "body": late_body}
        else:
            assert argv[2] == "graphql"
            response = {"data": {"repository": {"pullRequest": pr, "object": None}}}
        return CompletedProcess(argv, 0, json.dumps(response))

    monkeypatch.setattr(rt, "DATA", tmp_path)
    monkeypatch.setattr(rt, "sh", github)
    monkeypatch.setattr(rt, "await_api_budget", lambda: None)
    monkeypatch.setattr(rt, "spend_api_call", lambda: None)
    monkeypatch.setattr(rt, "_gh_bytes", lambda *args: b"diff")
    monkeypatch.setattr(
        rt,
        "continuations",
        lambda *args: {("o/r", 1610, "o/r#1610"): [{"ts": AT, "agent": "codex"}]},
    )
    (candidate,) = rt.select_closer_stalls()
    snapshot = rt.capture_snapshot(candidate)
    seen = []

    def prepare(ctx):
        seen.append(ctx["issue_body"])
        return "Capability block"

    for caps in ((), ("example",)):
        brief = rt.stall_brief(
            candidate, caps, "cursor", prep={"example": prepare}, template="{brief}\n{criteria}"
        )
        assert brief is not None
        assert "- [x]" not in brief
        assert old_body in brief
    assert snapshot["body"] == old_body
    assert seen == [old_body]
    assert live_reads == []

    saved = {**candidate, "body": late_body, "commands_from": "issue", "commands": [late_command]}
    (recovered,) = rt.stall_population([saved])
    assert recovered["commands"] == candidate["commands"]
    assert rt.fingerprint(recovered) != rt.fingerprint(saved)


def test_replay_uses_labels_at_the_stall_for_gh_and_preparers(monkeypatch, tmp_path):
    candidate = {
        "kind": "stall",
        "source": "closer",
        "repo": "o/r",
        "issue": 10,
        "pr": 1356,
        "base": "head",
        "stall_at": AT,
        "stall": {"pr_labels": ["agent:gemini", "verify:compare"]},
    }

    def event(kind, when, label):
        return {"__typename": kind, "createdAt": f"2026-12-10T{when}:00Z", "label": {"name": label}}

    pr = {
        "number": 1356,
        "createdAt": "2026-12-10T08:00:00Z",
        "comments": {"nodes": []},
        "reviews": {"nodes": []},
        "timelineItems": {
            "nodes": [
                event("LabeledEvent", "09:00", "agents:keepalive"),
                event("LabeledEvent", "09:30", "verify:compare"),
            ],
            "pageInfo": {"hasNextPage": True, "endCursor": "page-one"},
        },
    }
    remaining = {
        "nodes": [
            event("UnlabeledEvent", "10:00", "verify:compare"),
            event("LabeledEvent", "13:25", "agent:gemini"),
            event("LabeledEvent", "14:46", "verify:compare"),
            event("UnlabeledEvent", "15:00", "agents:keepalive"),
        ],
        "pageInfo": {"hasNextPage": False},
    }

    def github(argv, **kwargs):
        response = {"timelineItems": remaining} if "after=page-one" in argv else pr
        return CompletedProcess(
            argv, 0, json.dumps({"data": {"repository": {"pullRequest": response}}})
        )

    monkeypatch.setattr(rt, "DATA", tmp_path)
    monkeypatch.setattr(rt, "sh", github)
    monkeypatch.setattr(rt, "_gh_bytes", lambda *args: b"diff")
    snapshot = rt.capture_snapshot(candidate)
    code, output = rt.gh_answer(["pr", "view", "--json", "labels"], snapshot)
    assert code == 0
    assert json.loads(output)["labels"] == [{"name": "agents:keepalive"}]

    seen = []

    def prepare(ctx):
        seen.append(ctx["stall"]["pr_labels"])
        return "Capability block"

    rt.stall_brief(candidate, ("example",), "cursor", prep={"example": prepare}, template="{brief}")
    assert seen == [["agents:keepalive"]]


def test_pr_only_replay_recovers_title_from_first_rename_after_stall(monkeypatch, tmp_path):
    stall_title = "Rebuild the index"
    live_title = "Index repair complete"
    candidate = {
        "kind": "stall",
        "source": "closer",
        "repo": "o/r",
        "issue": 1610,
        "pr": 1610,
        "base": "head",
        "stall_at": AT,
        "title": live_title,
    }
    pr = {
        "number": 1610,
        "title": live_title,
        "createdAt": "2026-12-10T08:00:00Z",
        "comments": {"nodes": []},
        "reviews": {"nodes": []},
        "titleRenames": {
            "nodes": [{"createdAt": AT, "previousTitle": "Index", "currentTitle": stall_title}],
            "pageInfo": {"hasNextPage": True, "endCursor": "renames-one"},
        },
    }
    later_renames = {
        "nodes": [
            {
                "createdAt": "2026-12-10T12:00:00Z",
                "previousTitle": stall_title,
                "currentTitle": "Verify the repair",
            },
            {
                "createdAt": "2026-12-10T13:00:00Z",
                "previousTitle": "Verify the repair",
                "currentTitle": live_title,
            },
        ],
        "pageInfo": {"hasNextPage": True, "endCursor": "renames-two"},
    }
    reads = []

    def github(argv, **kwargs):
        reads.append(argv)
        response = {"titleRenames": later_renames} if "after=renames-one" in argv else pr
        return CompletedProcess(
            argv, 0, json.dumps({"data": {"repository": {"pullRequest": response}}})
        )

    monkeypatch.setattr(rt, "DATA", tmp_path)
    monkeypatch.setattr(rt, "sh", github)
    monkeypatch.setattr(rt, "_gh_bytes", lambda *args: b"diff")
    path = rt.snapshot_path(candidate)
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"version": "3", "title": live_title, "number": 1610, "head": "head", "at": AT})
    )

    snapshot = rt.capture_snapshot(candidate)
    assert snapshot["title"] == stall_title
    brief = rt.stall_brief(candidate, (), "cursor", prep={}, template="{brief}")
    assert brief is not None and stall_title in brief and live_title not in brief
    assert json.loads(rt.gh_answer(["pr", "view", "--json", "title"], snapshot)[1]) == {
        "title": stall_title
    }
    assert rt.capture_snapshot(candidate) == snapshot
    assert len(reads) == 2
    assert all(any("RENAMED_TITLE_EVENT" in arg for arg in read) for read in reads)

    pr["titleRenames"]["pageInfo"] = {"hasNextPage": False}
    assert rt.snapshot_from({"pullRequest": pr}, candidate)["title"] == live_title
