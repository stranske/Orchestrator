"""First-round report instruction, brief delivery rules, and local-loop status counts (#2009)."""

from __future__ import annotations

import json

import pytest

import dispatcher
import local_loop as ll
import rate_incidents
import roles


@pytest.fixture
def delegate_world(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    spawned: list[dict] = []

    monkeypatch.setattr(dispatcher.provision, "provision", lambda *a, **k: workspace)
    monkeypatch.setattr(dispatcher.provision, "worktree_path", lambda *a, **k: workspace)
    monkeypatch.setattr(dispatcher.repo_knowledge, "append_context", lambda prompt, *a, **k: prompt)
    monkeypatch.setattr(dispatcher, "_owner_decision_block", lambda *a, **k: "")
    monkeypatch.setattr(dispatcher, "_lane_capability_match", lambda *a, **k: None)
    monkeypatch.setattr(dispatcher.adapters, "model_identity", lambda *a, **k: "test-model")
    monkeypatch.setattr(dispatcher.adapters, "workspace_path", lambda path: path)
    monkeypatch.setattr(dispatcher.adapters, "broad_workspace_reason", lambda *a, **k: None)
    monkeypatch.setattr(
        dispatcher.adapters, "build_command", lambda agent, prompt, *a, **k: [agent, prompt]
    )
    monkeypatch.setattr(roles, "activate_dispatch_roles", lambda a, prompt, **k: {"prompt": prompt})
    monkeypatch.setattr(dispatcher, "_agent_runtime_prelude", lambda *a, **k: "")
    monkeypatch.setattr(dispatcher, "_auth_prelude", lambda *a, **k: "")
    monkeypatch.setattr(dispatcher, "linked_open_prs", lambda *a, **k: [])
    monkeypatch.setattr(dispatcher.claims, "reap_stale", lambda: None)
    monkeypatch.setattr(dispatcher.claims, "claim", lambda *a, **k: True)
    monkeypatch.setattr(dispatcher.claims, "release", lambda *a, **k: None)
    monkeypatch.setattr(dispatcher, "_delegate_lane_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(dispatcher.feedback, "record_run", lambda *a, **k: None)
    monkeypatch.setattr(dispatcher, "DISPATCH_LOG_DIR", tmp_path / "logs")

    def fake_spawn(plan: dict) -> int:
        plan["run_id"] = f"test-run-{len(spawned) + 1}"
        spawned.append(plan)
        return 100 + len(spawned)

    monkeypatch.setattr(dispatcher, "_spawn", fake_spawn)
    return spawned


@pytest.fixture
def loop_state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(ll, "STATE_DIR", tmp_path / "loop")
    monkeypatch.setattr(ll, "DISPATCH_LOG_DIR", tmp_path / "dispatch-logs")
    monkeypatch.setattr(rate_incidents, "HANDOFF", tmp_path)
    monkeypatch.setattr(rate_incidents, "INCIDENT_FILE", tmp_path / "rate-limit-incidents.ndjson")
    return tmp_path


def test_a_brief_carries_the_report_line_and_delivery_rules(delegate_world):
    spawned = delegate_world

    # Route 1: supplied brief (opener path)
    brief_out = dispatcher.delegate(
        "cursor",
        "stranske/Product#7",
        "opener",
        "Implement the cache and add unit tests.",
        task_type="implement",
    )
    assert "error" not in brief_out, brief_out
    brief_prompt = spawned[-1]["argv"][1]
    assert brief_prompt.count(dispatcher.DELIVERY_RULES) == 1
    assert brief_prompt.count(ll.REPORT_INSTRUCTION) == 1
    assert "T1, T2" in brief_prompt and "A1, A2" in brief_prompt

    # Route 2: without a brief (build_prompt fallback)
    no_brief_out = dispatcher.delegate(
        "cursor",
        "stranske/Product#8",
        "opener",
        "",
        task_type="implement",
    )
    assert "error" not in no_brief_out, no_brief_out
    no_brief_prompt = spawned[-1]["argv"][1]
    assert no_brief_prompt.count(dispatcher.DELIVERY_RULES) == 1
    assert no_brief_prompt.count(ll.REPORT_INSTRUCTION) == 1

    # Non-delivery task types receive neither text
    review_out = dispatcher.delegate(
        "cursor",
        "stranske/Product#9",
        "opener",
        "Review PR #9.",
        task_type="review",
    )
    assert "error" not in review_out, review_out
    review_prompt = spawned[-1]["argv"][1]
    assert dispatcher.DELIVERY_RULES not in review_prompt
    assert ll.REPORT_INSTRUCTION not in review_prompt

    # A brief that already carries the report instruction (e.g. a local_loop round) does not duplicate it
    round_prompt = ll.build_prompt(
        {"target": "stranske/Product#10", "rounds": []},
        {"headRefName": "cursor/issue-10", "number": 10},
        {"body": "## Tasks\n- [ ] Fix bug\n\n## Acceptance Criteria\n- [ ] Test passes\n"},
        "CI FAILURE on head abc12345: tests",
        [],
        None,
    )
    round_out = dispatcher.delegate(
        "cursor",
        "stranske/Product#10",
        "closer",
        round_prompt,
        task_type="implement",
    )
    assert "error" not in round_out, round_out
    dispatched_round_prompt = spawned[-1]["argv"][1]
    assert dispatched_round_prompt.count(ll.REPORT_INSTRUCTION) == 1
    assert dispatched_round_prompt.count(dispatcher.DELIVERY_RULES) == 1


def test_an_echoed_prompt_is_not_a_report(delegate_world):
    spawned = delegate_world

    dispatcher.delegate(
        "cursor",
        "stranske/Product#7",
        "opener",
        "Implement the cache.",
        task_type="implement",
    )
    brief_prompt = spawned[-1]["argv"][1]

    dispatcher.delegate(
        "cursor",
        "stranske/Product#8",
        "opener",
        "",
        task_type="implement",
    )
    no_brief_prompt = spawned[-1]["argv"][1]

    loop_prompt = ll.build_prompt(
        {"target": "stranske/Product#9", "rounds": []},
        {"headRefName": "cursor/issue-9", "number": 9},
        {"body": "## Tasks\n- [ ] One\n- [ ] Two\n\n## Acceptance Criteria\n- [ ] Check\n"},
        "CI is green but 3 task/criterion box(es) are unchecked: T1, T2, A1.",
        [],
        None,
    )

    for text in (brief_prompt, no_brief_prompt, loop_prompt, ll.REPORT_INSTRUCTION):
        assert ll.claimed_ids(text) == set()
        assert ll.claimed_ids(text.replace("`", "")) == set()


def test_first_round_report_needs_no_second_round(loop_state_dir):
    issue_body = (
        "## Scope\nMake the widget fast.\n\n"
        "## Tasks\n- [ ] Add a cache\n- [ ] Wire it into the widget\n\n"
        "## Acceptance Criteria\n- [ ] `pytest tests/test_widget.py` passes\n"
    )
    pr = {
        "number": 3,
        "state": "OPEN",
        "isDraft": False,
        "headRefName": "codex/issue-7",
        "headRefOid": "h1",
        "body": "Closes #7",
        "author": {"login": "stranske"},
        "repository": {"nameWithOwner": "o/r"},
        "labels": {"nodes": [{"name": "agent:codex"}, {"name": ll.LABEL}]},
        "closingIssuesReferences": {
            "nodes": [{"number": 7, "title": "t", "state": "OPEN", "body": issue_body}]
        },
        "reviewThreads": {"nodes": []},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "oid": "h1",
                        "statusCheckRollup": {"state": "SUCCESS", "contexts": {"nodes": []}},
                    }
                }
            ]
        },
    }

    class FakeGH:
        def __init__(self):
            self.calls: list[tuple] = []

        def looped_prs(self):
            return [pr]

        def set_issue_body(self, repo, n, body):
            self.calls.append(("body", n, body))

        def comment(self, repo, n, body):
            self.calls.append(("comment", n, body))

        def merged_prs(self):
            return []

        def closed_unmerged_prs(self):
            return []

    gh = FakeGH()
    launches: list[dict] = []
    tick = ll.Tick(
        gh,
        apply=True,
        now=lambda: 1000.0,
        running=lambda targets: False,
        capacity=lambda: {"ok": True, "reason": "local agents 0/3", "drainable": 0},
        rotate=lambda task, tried: None,
        hosted_agent=lambda task, current: "codex",
        acceptance=lambda *a: {"result": "UNRUNNABLE", "detail": "no gate commands"},
        launch=lambda *a, **k: launches.append({"args": a, "kwargs": k}) or {"pid": 1},
        record_handoff=lambda *a: None,
        record_unproductive=lambda *a: None,
        log_reader=lambda path: "All checks green.\nLOOP-TASKS-DONE: T1, T2, A1\n",
    )
    tick.run()

    assert tick.items[0]["action"] == "done"
    assert launches == []
    bodies = [c[2] for c in gh.calls if c[0] == "body"]
    assert bodies and all(item["done"] for item in ll.checklist(bodies[-1]))
    st = json.loads(ll.state_path("o/r#3").read_text())
    assert st["rounds"][0]["ticked"] == ["A1", "T1", "T2"]
    assert ll.status(gh)["first_round_credited"] == 1
    assert ll.status(gh)["unchecked_no_push_rounds"] == 0


def test_local_loop_rules_include_shared_report_and_documents_sentence():
    prompt = ll.build_prompt(
        {"target": "o/r#1", "rounds": []},
        {"headRefName": "codex/issue-1", "number": 1},
        {"body": "## Tasks\n- [ ] Do thing\n\n## Acceptance Criteria\n- [ ] Verified\n"},
        "CI is green but 2 task/criterion box(es) are unchecked: T1, A1.",
        [],
        None,
    )
    assert ll.REPORT_INSTRUCTION in prompt
    assert ll.DELIVERY_DOCUMENTS_RULE in prompt
    assert ll.DELIVERY_DOCUMENTS_RULE in dispatcher.DELIVERY_RULES
    assert "docs/evidence/" in prompt


def test_status_json_counts_first_round_credited_and_unchecked_no_push_rounds(
    loop_state_dir, monkeypatch, capsys
):
    ll.STATE_DIR.mkdir(parents=True, exist_ok=True)
    # PR 1: round 1 credited with multiple boxes (counts as 1 PR); no unchecked-no-push rounds.
    ll.state_path("o/r#1").write_text(
        json.dumps(
            {
                "target": "o/r#1",
                "status": "done",
                "rounds": [
                    {
                        "n": 1,
                        "cause": "start",
                        "closed": True,
                        "pushed": True,
                        "ticked": ["T1", "A1"],
                    },
                ],
            }
        )
    )
    # PR 2: round 1 not credited; two closed unchecked-boxes rounds that pushed nothing (one rotated),
    # one that pushed, one open, one never_ran, and one CI failure no-push round.
    ll.state_path("o/r#2").write_text(
        json.dumps(
            {
                "target": "o/r#2",
                "status": "active",
                "rounds": [
                    {"n": 1, "cause": "start", "closed": True, "pushed": True, "ticked": []},
                    {
                        "n": 2,
                        "cause": "CI is green but 2 task/criterion box(es) are unchecked: T1, A1.",
                        "closed": True,
                        "pushed": False,
                        "ticked": [],
                    },
                    {
                        "n": 3,
                        "cause": (
                            "agent rotated after 1 unproductive round(s). "
                            "CI is green but 2 task/criterion box(es) are unchecked: T1, A1."
                        ),
                        "closed": True,
                        "pushed": False,
                        "ticked": [],
                    },
                    {
                        "n": 4,
                        "cause": "CI is green but 2 task/criterion box(es) are unchecked: T1, A1.",
                        "closed": True,
                        "pushed": True,
                        "ticked": ["T1"],
                    },
                    {
                        "n": 5,
                        "cause": "CI is green but 1 task/criterion box(es) are unchecked: A1.",
                        "closed": True,
                        "never_ran": "short_exit",
                        "pushed": False,
                    },
                    {
                        "n": 6,
                        "cause": "CI FAILURE on head deadbeef: Gate / tests",
                        "closed": True,
                        "pushed": False,
                    },
                    {
                        "n": 7,
                        "cause": "CI is green but 1 task/criterion box(es) are unchecked: A1.",
                    },
                ],
            }
        )
    )
    # PR 3: round 1 credited AND one unchecked-no-push round later (e.g. remaining box).
    ll.state_path("o/r#3").write_text(
        json.dumps(
            {
                "target": "o/r#3",
                "status": "handed-off",
                "rounds": [
                    {"n": 1, "cause": "start", "closed": True, "pushed": True, "ticked": ["T1"]},
                    {
                        "n": 2,
                        "cause": "CI is green but 1 task/criterion box(es) are unchecked: A1.",
                        "closed": True,
                        "pushed": False,
                    },
                ],
            }
        )
    )

    class StubGH:
        def merged_prs(self):
            return []

        def closed_unmerged_prs(self):
            return []

    monkeypatch.setattr(ll, "GitHub", StubGH)
    assert ll.main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["first_round_credited"] == 2
    assert payload["unchecked_no_push_rounds"] == 3
