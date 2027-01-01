"""The panel reaches every high-stakes merge, whichever lane made it (2026-12-22: 1 of 76 closer
merges had one). Nothing here spawns: GitHub and the panel are both injected."""

import json
import re
from types import SimpleNamespace

import pytest

import adversarial
import adversarial_sweep as sweep
import cadence_registry
import durability_sweep
import paths
import value_chain_monitor as vcm

NOW = vcm.ADVERSARIAL_TRIGGER_LIVE + 10 * 86400
HEAD = "a" * 40
MERGE = "c" * 40
# Through the sweep, which calls it: on a main without the module the tests below fail, not this file's import.
pass_followups = getattr(sweep, "pass_followups", None)


def fact(age_h=5, lines=600, labels=(), path="src/x.py"):
    return {
        "title": "t",
        "labels": list(labels),
        "source_labels": [],
        "source_labels_complete": True,
        "paths": [path],
        "files_total": 1,
        "additions": lines,
        "deletions": 0,
        "created_ts": NOW - int(age_h * 3600) - 60,
        "merged_ts": NOW - int(age_h * 3600),
        "commits": 1,
    }


class GitHub:
    """The search and `gh pr view`, over {ref: (branch, author[, merge_commit])}."""

    def __init__(self, rows, *, total=None, down=False, followups=0):
        self.rows, self.total, self.down, self.queries = rows, total, down, []
        self.followups = followups
        self.followup_queries = []

    def __call__(self, args):
        if args[:3] == ["gh", "pr", "view"]:
            branch = self.rows[f"{args[5]}#{args[3]}"][0]
            return {"headRefOid": HEAD, "headRefName": branch}
        query = next(a for a in args if a.startswith("q="))
        if "is:issue is:open" in query:
            self.followup_queries.append(query)
            if self.followups is None:
                return None
            nodes = [{"title": f"Adversarial review follow-up: {n}"} for n in range(self.followups)]
            nodes.append({"title": "Discuss Adversarial review follow-up ownership"})
            return {"data": {"search": {"issueCount": len(nodes), "nodes": nodes}}}
        self.queries.append(query)
        if self.down:
            return None
        nodes = []
        for ref, row in self.rows.items():
            branch, login = row[0], row[1]
            merge_commit = row[2] if len(row) >= 3 else MERGE
            node = {
                "number": int(ref.split("#")[1]),
                "headRefName": branch,
                "headRefOid": HEAD,
                "mergeCommit": {"oid": merge_commit} if merge_commit else None,
                "author": {"login": login},
                "repository": {"nameWithOwner": ref.split("#")[0]},
            }
            nodes.append(node)
        first = len(self.queries) == 1
        return {
            "data": {
                "search": {
                    "issueCount": (self.total or len(nodes)) if first else 0,
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": nodes if first else [],
                }
            }
        }


class Panels:
    def __init__(self, status="scheduled_after_merge"):
        self.calls, self.status = [], status

    def __call__(self, target, head, context, exclude, *, close_sources):
        self.calls.append((target, head, set(exclude), close_sources))
        return {"status": self.status, "pid": 1000 + len(self.calls)}


def go(tmp_path, rows, facts, *, now=NOW, panels=None, github=None, alive=lambda pid: False, **kw):
    panels = panels or Panels()
    report = sweep.run(
        state_dir=tmp_path,
        now=now,
        env=kw.pop("env", {}),
        gh_json=github or GitHub(rows),
        fetch_fn=lambda repo, numbers: {
            n: facts[f"{repo}#{n}"] for n in numbers if f"{repo}#{n}" in facts
        },
        spawn_fn=panels,
        alive=alive,
        **kw,
    )
    return report, panels


def record(
    tmp_path,
    target,
    verdict,
    head=HEAD,
    *,
    evaluated_head=MERGE,
    reviewed_by=("gemini",),
    name=None,
    recorded_at=NOW,
):
    folder = tmp_path / adversarial.PANEL_ARTIFACT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    key = name or re.sub(r"\W", "_", target)
    result = {"verdict": verdict}
    if evaluated_head is not None:
        result["evaluated_head"] = evaluated_head
    if reviewed_by is not None:
        result["reviewed_by"] = list(reviewed_by)
    (folder / f"{key}.json").write_text(
        json.dumps({"target": target, "head": head, "recorded_at": recorded_at, "result": result})
    )
    (folder / f"{key}.followup.json").write_text(json.dumps({"issue": 1}))


R = "stranske/Ready"


def test_a_backlog_fills_every_free_place(tmp_path, monkeypatch):
    monkeypatch.setattr(sweep, "MAX_RUNNING", 2)
    monkeypatch.setattr(sweep, "MAX_STARTS_PER_DAY", 48)
    facts = {f"{R}#{n}": fact() for n in range(1, 31)}
    rows = {ref: ("codex/x", "stranske") for ref in facts}
    report, panels = go(tmp_path, rows, facts)
    assert report["counts"]["drainable"] == 30
    assert report["counts"]["running"] == 0
    assert len(panels.calls) == len(report["started"]) == 2
    assert report["waiting"] == 28 and report["can_start_now"] == 2
    assert report["last_24h"]["first_starts"] == 2
    report, panels = go(tmp_path, rows, facts, now=NOW + 1, alive=lambda pid: pid == 1001)
    assert report["counts"]["running"] == 1 and len(panels.calls) == 1

    # A retry spends one of the daily slots even though it does not count as a first start.
    state_path = tmp_path / sweep.STATE_FILE
    state = json.loads(state_path.read_text())
    cap_now = NOW + 3600
    first = cap_now - sweep.DAY_S + 1
    state["starts"] = {
        f"{R}#{n}": [{"ts": first}, {"ts": first + sweep.RETRY_AFTER_S}] for n in range(1, 25)
    }
    state_path.write_text(json.dumps(state))
    report, panels = go(tmp_path, rows, facts, now=cap_now)
    assert report["can_start_now"] == 0 and panels.calls == []
    report, panels = go(tmp_path, rows, facts, now=cap_now + 1)
    assert report["can_start_now"] == 2 and len(panels.calls) == 2


@pytest.mark.parametrize("file_total", [4, 101, None], ids=["complete", "truncated", "legacy"])
def test_the_largest_product_change_goes_first(tmp_path, file_total):
    def from_files(files, total):
        return sweep.fleet_shapes._fact_from_graphql(
            {"mergedAt": sweep._iso(NOW - 5 * 3600), "files": {"nodes": files, "totalCount": total}}
        )

    files = [
        {"path": "src/x.py", "additions": 99, "deletions": 1},
        {"path": "tests/test_x.py", "additions": 800, "deletions": 0},
        {"path": "docs/x.md", "additions": 700, "deletions": 0},
        {"path": "src/generated/x.py", "additions": 600, "deletions": 0},
    ]
    large_total = from_files(files, file_total)
    if file_total is None:
        del large_total["file_changes"]
    large_product = from_files([{"path": "src/y.py", "additions": 400, "deletions": 200}], 1)
    facts = {f"{R}#1": large_total, f"{R}#2": large_product}
    rows = {ref: ("codex/x", "stranske") for ref in facts}
    _, panels = go(tmp_path, rows, facts)
    ordered = [f"{R}#2", f"{R}#1"] if file_total == 4 else [f"{R}#1", f"{R}#2"]
    assert [call[0] for call in panels.calls] == ordered


def test_a_merge_leaves_the_list_after_three_days_and_is_counted(tmp_path):
    target = f"{R}#1"
    facts = {target: fact(age_h=5 * 24)}
    rows = {target: ("codex/x", "stranske")}
    state_path = tmp_path / sweep.STATE_FILE
    state_path.write_text(json.dumps({"starts": {}}))
    # The first pass after upgrade cannot start the panel. The old merge gets a fresh three days.
    report, panels = go(tmp_path, rows, facts, panels=Panels("spawn_failed"))
    assert len(panels.calls) == 1 and report["waiting"] == 1
    assert json.loads(state_path.read_text())["first_seen"] == {target: NOW}
    assert report["last_24h"]["arrived"] == 1
    cutoff = NOW + 3 * 86400
    report, _ = go(tmp_path, rows, facts, now=cutoff - 1, panels=Panels("spawn_failed"))
    assert report["waiting"] == 1 and report["last_24h"]["dropped"] == 0

    report, panels = go(tmp_path, rows, facts, now=cutoff)
    assert panels.calls == []
    assert json.loads(state_path.read_text())["not_read"] == {target: cutoff}
    assert report["counts"]["not_read"] == 1 and report["waiting"] == 0
    assert report["last_24h"]["dropped"] == 1
    assert "dropped as not read 1" in sweep.summary_line(report)
    demand = vcm._merged_pr_populations(cutoff, tmp_path / "fleet-shapes-facts.json")
    assert demand[vcm.ADVERSARIAL_CAPABILITY]["demand"] == 1

    report, panels = go(tmp_path, rows, facts, now=cutoff + 86400)
    assert panels.calls == []
    assert report["counts"]["not_read"] == 1 and report["last_24h"]["dropped"] == 0


def test_the_passes_of_a_day_reach_the_daily_limit(tmp_path):
    """On 31 December 77 merges arrived and 48 reviews started: a day of passes must start more."""
    facts = {f"{R}#{n}": fact() for n in range(1, 131)}
    rows = {ref: ("codex/x", "stranske") for ref in facts}
    for n in range(14):  # each review is over, with its verdict, before the next pass
        now = NOW + n * 6000
        report, panels = go(tmp_path, rows, facts, now=now)
        assert len(panels.calls) <= sweep.MAX_RUNNING
        for target, head, *_ in panels.calls:
            record(tmp_path, target, "PASS", head, recorded_at=now + 90)
    assert report["last_24h"]["first_starts"] == sweep.MAX_STARTS_PER_DAY > 77


def test_many_open_followups_slow_the_reviews(tmp_path, monkeypatch):
    monkeypatch.setattr(sweep, "MAX_RUNNING", 2)
    facts = {f"{R}#{n}": fact() for n in range(1, 6)}
    rows = {ref: ("codex/x", "stranske") for ref in facts}
    for hours, count, expected in ((0, 31, 1), (1, 30, 2), (2, None, 1)):
        github = GitHub(rows, followups=count)
        report, panels = go(tmp_path, rows, facts, now=NOW + hours * 3600, github=github)
        assert len(github.followup_queries) == 1
        assert report["open_followups"] == count
        assert len(panels.calls) == report["can_start_now"] == expected


def test_an_empty_backlog_prints_zero(tmp_path):
    report, _ = go(tmp_path, {}, {})
    line = sweep.summary_line(report)
    assert "waiting 0, can start now 0, open follow-ups 0 (limit 30)" in line
    assert (
        "last 24h: arrived 0, started for the first time 0, reviewed without a sweep start 0, "
        "dropped as not read 0" in line
    )

    target = f"{R}#1"
    record(tmp_path, target, "PASS", recorded_at=NOW + 3600)
    report, panels = go(
        tmp_path, {target: ("codex/x", "stranske")}, {target: fact()}, now=NOW + 3600
    )
    assert panels.calls == []
    assert report["last_24h"]["arrived"] == report["last_24h"]["reviewed_elsewhere"] == 1
    report, _ = go(tmp_path, {}, {}, now=NOW + 3600 + 86400)
    assert report["last_24h"]["arrived"] == report["last_24h"]["reviewed_elsewhere"] == 0


def test_a_closer_merge_nobody_asked_a_panel_for_gets_one(tmp_path):
    rows = {f"{R}#1": ("cursor/issue-9", "stranske")}
    report, panels = go(tmp_path, rows, {f"{R}#1": fact(labels=["agent:codex"])})
    # the author by label and by branch are both kept out of the reviewer's seat, and the source
    # issue stays with the lane that merged it
    assert panels.calls == [(f"{R}#1", HEAD, {"codex", "cursor"}, False)]
    assert report["merge_list"] == "complete"
    assert "unreviewed 1 (drainable 1" in sweep.summary_line(report)


def test_the_backlog_is_the_monitors_own_demand(tmp_path):
    facts = {
        f"{R}#1": fact(),
        f"{R}#2": fact(lines=5),
        f"{R}#3": fact(path=".github/workflows/a.yml", lines=1),
        f"{R}#4": fact(age_h=11 * 24),  # merged before the trigger went live
    }
    rows = {ref: ("codex/x", "stranske") for ref in facts}
    report, _ = go(tmp_path, rows, facts, dry_run=True)
    demand = vcm._merged_pr_populations(NOW, tmp_path / "fleet-shapes-facts.json")
    assert sum(report["counts"].values()) == demand[vcm.ADVERSARIAL_CAPABILITY]["demand"] == 2
    assert report["drainable"] == [f"{R}#1", f"{R}#3"]


def test_newest_breaks_product_size_ties_and_verdicts_drain_to_zero(tmp_path):
    facts = {f"{R}#1": fact(age_h=30), f"{R}#2": fact(age_h=4)}
    rows = {ref: ("codex/x", "stranske") for ref in facts}
    _, panels = go(tmp_path, rows, facts)
    assert [c[0] for c in panels.calls] == [f"{R}#2", f"{R}#1"]
    record(tmp_path, f"{R}#2", "BLOCKED")
    record(tmp_path, f"{R}#1", "PASS")
    report, panels = go(tmp_path, rows, facts)
    assert panels.calls == [] and report["counts"]["reviewed"] == 2
    assert "reviewed 2; unreviewed 0 (drainable 0" in sweep.summary_line(report)


def test_running_and_waiting_merges_are_not_started_twice(tmp_path, monkeypatch):
    monkeypatch.setattr(sweep, "MAX_RUNNING", 2)
    facts = {f"{R}#{n}": fact(age_h=3 + n) for n in range(1, 5)}
    rows = {ref: ("codex/x", "stranske") for ref in facts}
    for expected in (2, 0):  # MAX_RUNNING panels at once
        report, panels = go(tmp_path, rows, facts, alive=lambda pid: True)
        assert len(panels.calls) == expected
    assert report["counts"]["running"] == sweep.MAX_RUNNING
    young, panels = go(tmp_path / "young", {f"{R}#9": ("x", "stranske")}, {f"{R}#9": fact(age_h=1)})
    assert (
        panels.calls == [] and young["counts"]["waiting"] == 1
    )  # merge_guard's own may be running


def test_an_inconclusive_panel_is_retried_later_then_named_as_given_up(tmp_path):
    rows, facts = {f"{R}#1": ("codex/x", "stranske")}, {f"{R}#1": fact()}
    record(tmp_path, f"{R}#1", "INCONCLUSIVE")
    now = NOW
    for _ in range(sweep.MAX_STARTS):
        _, panels = go(tmp_path, rows, facts, now=now)
        assert len(panels.calls) == 1
        _, panels = go(tmp_path, rows, facts, now=now + 3600)
        assert panels.calls == []
        now += sweep.RETRY_AFTER_S
    report, panels = go(tmp_path, rows, facts, now=now)
    assert panels.calls == [] and report["gave_up"] == [f"{R}#1"]
    assert f"gave up on {R}#1" in sweep.summary_line(report)


def test_a_panel_that_never_started_spends_no_attempt_and_yields_the_slot(tmp_path):
    facts = {f"{R}#1": fact(age_h=4), f"{R}#2": fact(age_h=5)}
    rows = {ref: ("codex/x", "stranske") for ref in facts}
    _, panels = go(tmp_path, rows, facts, panels=Panels("spawn_failed"))
    assert [c[0] for c in panels.calls] == [f"{R}#1", f"{R}#2"]
    assert json.loads((tmp_path / sweep.STATE_FILE).read_text())["starts"] == {}


def test_an_outage_stops_after_three_starts_is_named_and_does_not_hold_the_front(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(sweep, "MAX_RUNNING", 2)
    facts = {f"{R}#{n}": fact(age_h=3 + n) for n in range(1, 6)}
    rows = {ref: ("codex/x", "stranske") for ref in facts}
    report, panels = go(tmp_path, rows, facts, panels=Panels("spawn_failed"))
    assert [c[0] for c in panels.calls] == [f"{R}#1", f"{R}#2", f"{R}#3"]
    assert f"could not start {R}#1 (spawn_failed)" in sweep.summary_line(report)
    report, _ = go(tmp_path, rows, facts, now=NOW + 3600)
    assert [s["target"] for s in report["started"]] == [f"{R}#4", f"{R}#5"]


def test_an_unread_merge_list_holds_the_watermark_and_still_drains(tmp_path):
    rows, facts = {f"{R}#1": ("codex/x", "stranske")}, {f"{R}#1": fact()}
    go(tmp_path, rows, facts, dry_run=True)
    for github in (GitHub(rows, down=True), GitHub(rows, total=5)):  # down, and a short answer
        report, _ = go(tmp_path, rows, facts, github=github, now=NOW + 60)
        assert report["merge_list"] == "unread" and "lower bound" in sweep.summary_line(report)
        assert json.loads((tmp_path / sweep.STATE_FILE).read_text())["listed_through"] is None
    assert report["counts"]["drainable"] + report["counts"]["waiting"] == 1
    github = GitHub({**rows, f"{R}#2": ("codex/y", "stranske")})
    report, _ = go(tmp_path, github.rows, facts, github=github, now=NOW + 90)
    assert report["merge_list"] == "missing 1 PRs' facts"
    go(tmp_path, rows, facts, now=NOW + 120)
    github = GitHub(rows)
    go(tmp_path, rows, facts, github=github, now=NOW + 180)
    start = sweep._iso(NOW + 120 - sweep.LIST_OVERLAP_S)
    assert len(github.queries) == 1 and f"merged:{start}.." in github.queries[0]


def test_a_verdict_on_an_earlier_head_leaves_the_merge_owed(tmp_path):
    rows, facts = {f"{R}#1": ("codex/x", "stranske")}, {f"{R}#1": fact()}
    record(tmp_path, f"{R}#1", "PASS", head="b" * 40, evaluated_head="b" * 40)
    report, panels = go(tmp_path, rows, facts, now=NOW + 86400)
    assert report["counts"]["reviewed"] == 0 and len(panels.calls) == 1
    record(tmp_path, f"{R}#1", "PASS")
    report, _ = go(tmp_path, {}, facts, now=NOW + 10 * 86400)  # the merge commit is remembered
    assert report["counts"]["reviewed"] == 1
    (
        tmp_path / sweep.STATE_FILE
    ).unlink()  # no remembered merge commit and no listing: not reviewed
    down = GitHub(rows, down=True)
    report, _ = go(tmp_path, rows, facts, now=NOW + 10 * 86400, github=down, dry_run=True)
    assert report["counts"]["reviewed"] == 0


def test_a_placeholder_without_a_merge_date_is_read_again_and_replaced(tmp_path):
    rows, facts = {f"{R}#1": ("codex/x", "stranske")}, {f"{R}#1": fact()}
    sweep.fleet_shapes.save_facts(
        tmp_path, {f"{R}#1": {"unavailable": True, "attempted_ts": NOW - 9}}, now=NOW
    )
    # Still unreadable, then returned without a merge date: counted, and the watermark waits.
    for answer in ({}, {f"{R}#1": {**fact(), "merged_ts": None}}):
        report, _ = go(tmp_path, rows, answer)
        assert report["merge_list"] == "missing 1 PRs' facts"
        assert json.loads((tmp_path / sweep.STATE_FILE).read_text())["listed_through"] is None
    report, _ = go(tmp_path, rows, facts)
    assert report["merge_list"] == "complete" and sum(report["counts"].values()) == 1


def test_generated_prs_and_other_repos_are_not_owed_a_panel(tmp_path):
    rows = {
        f"{R}#1": ("sync/workflows-abc", "stranske"),
        f"{R}#2": ("renovate/x", "renovate[bot]"),
        "stranske/Collab-Admin#3": ("codex/x", "stranske"),
    }
    listed = sweep.list_merged(NOW - 60, NOW, gh_json=GitHub(rows))
    assert listed == {}


def test_a_torn_panel_record_is_an_error_not_an_unreviewed_merge(tmp_path):
    folder = tmp_path / adversarial.PANEL_ARTIFACT_DIR
    folder.mkdir()
    (folder / "x.json").write_text("{")
    with pytest.raises(ValueError):
        go(tmp_path, {f"{R}#1": ("codex/x", "stranske")}, {f"{R}#1": fact()})


@pytest.mark.parametrize("flag", ["ORCH_RUN_ADVERSARIAL_REVIEW", "ORCH_ADVERSARIAL_SHAPE_TRIGGER"])
def test_the_panel_switches_stop_the_sweep(tmp_path, flag):
    rows, facts = {f"{R}#1": ("codex/x", "stranske")}, {f"{R}#1": fact()}
    report, panels = go(tmp_path, rows, facts, env={flag: "0"})
    assert report["status"] == "off" and panels.calls == []


def test_the_detached_command_leaves_the_source_issue_to_the_merging_lane(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    seen = []

    class Proc:
        pid = 7

    def popen(cmd, **kw):
        seen.append(cmd)
        return Proc()

    for close in (True, False):
        adversarial.spawn_post_merge_panel(
            f"{R}#1",
            HEAD,
            "c",
            set(),
            close_sources=close,
            popen=popen,
            merge_head_fn=lambda t: HEAD,
        )
    assert ["--keep-source-issues" in cmd for cmd in seen] == [False, True]

    calls = []

    class Done:
        def __init__(self, out):
            self.returncode, self.stdout, self.stderr = 0, out, ""

    source = {"number": 9, "repository": {"owner": {"login": "stranske"}, "name": "Ready"}}
    replies = {
        ("issue", "create"): f"https://github.com/{R}/issues/5\n",
        ("pr", "view"): json.dumps({"state": "MERGED", "closingIssuesReferences": [source]}),
        ("issue", "view"): json.dumps({"state": "OPEN"}),
    }

    def gh(cmd):
        calls.append(cmd[1:3])
        return Done(replies.get(tuple(cmd[1:3]), "[]"))

    outcome = {"verdict": "BLOCKED", "key": "sha256:" + "b" * 64, "result": {"blockers": []}}
    out = adversarial.file_followup(f"{R}#1", HEAD, outcome, gh=gh, close_sources=False)
    assert out["filed"] and out["issue"] == 5 and "closure_complete" not in out
    assert ["issue", "close"] not in calls and ["pr", "view"] not in calls
    # A caller that does own the source issue can still close it afterwards.
    out = adversarial.file_followup(f"{R}#1", HEAD, outcome, gh=gh)
    assert out["closure_complete"] and out["closed_source"] == [f"{R}#9"]
    assert calls.count(["issue", "close"]) == 1 and calls.count(["issue", "create"]) == 1

    # A closure that failed stays owed through a sweep call, and the retry files nothing new.
    outcome["key"] = "sha256:" + "c" * 64
    merged = replies.pop(("pr", "view"))
    out = adversarial.file_followup(f"{R}#1", HEAD, outcome, gh=gh)
    assert out["filed"] and out["closure_complete"] is False
    out = adversarial.file_followup(f"{R}#1", HEAD, outcome, gh=gh, close_sources=False)
    assert out["closure_complete"] is False and out["sources_left_to"]
    replies["pr", "view"] = merged
    out = adversarial.file_followup(f"{R}#1", HEAD, outcome, gh=gh)
    assert out["closure_complete"] and not out["filed"]
    assert calls.count(["issue", "close"]) == 2 and calls.count(["issue", "create"]) == 2


def test_the_active_tick_runs_the_sweep_every_hour():
    row = next(r for r in cadence_registry.CADENCE_STEPS if r["key"] == "adversarial-sweep")
    assert row["cadence_days"] == cadence_registry.CADENCE_DAYS_FOR["hourly"]
    shell = (paths.REPO_ROOT / "orchestrate.sh").read_text()
    assert shell.count('"$ORCH/adversarial_sweep.py"') == 1


def test_pr_head_pass_and_author_verdict_do_not_suppress_merge_commit_review(tmp_path):
    """Regression test for #1957: neither a pre-merge PR-head PASS nor an author-reviewed verdict
    may suppress post-merge review of the actual squash or merge commit on main."""
    pr_head = HEAD
    merge_sha = "b" * 40
    target = f"{R}#1"
    rows = {target: ("codex/x", "stranske", merge_sha)}
    facts = {target: fact(labels=["agent:claude"])}

    # 1. Pre-merge PR-head PASS (evaluated_head == headRefOid != mergeCommit.oid) must not count.
    record(
        tmp_path,
        target,
        "PASS",
        head=pr_head,
        evaluated_head=pr_head,
        reviewed_by=("gemini",),
        name="premerge_pass",
    )
    report, panels = go(tmp_path, rows, facts)
    assert report["counts"]["reviewed"] == 0 and len(panels.calls) == 1
    assert (
        sweep.panel_review_times(tmp_path, {target: merge_sha}, {target: {"codex", "claude"}}) == {}
    )

    # 2. Verdict missing evaluated_head must not count.
    record(
        tmp_path,
        target,
        "PASS",
        head=merge_sha,
        evaluated_head=None,
        reviewed_by=("gemini",),
        name="missing_eval_head",
    )
    # 3. Author-reviewed verdicts on the actual merge commit (branch author, label author, mixed,
    # or missing reviewer identity) must not suppress review.
    for suffix, reviewers in (
        ("branch_author", ("codex",)),
        ("label_author", ("claude",)),
        ("mixed_author", ("gemini", "codex")),
        ("unknown_reviewer", None),
    ):
        record(
            tmp_path,
            target,
            "PASS",
            head=pr_head,
            evaluated_head=merge_sha,
            reviewed_by=reviewers,
            name=suffix,
        )
    report, _ = go(tmp_path, rows, facts, dry_run=True)
    assert report["counts"]["reviewed"] == 0
    # Unlisted run must also retain branch/author exclusion from saved state.
    report, _ = go(tmp_path, {}, facts, now=NOW + 10 * 86400, dry_run=True)
    assert report["counts"]["reviewed"] == 0
    assert (
        sweep.panel_review_times(tmp_path, {target: merge_sha}, {target: {"codex", "claude"}}) == {}
    )

    # 4. Null mergeCommit must not fall back to headRefOid and accept the pre-merge PR-head PASS.
    null_dir = tmp_path / "null_merge"
    record(null_dir, target, "PASS", head=pr_head, evaluated_head=pr_head, reviewed_by=("gemini",))
    report, _ = go(
        null_dir, {target: ("codex/x", "stranske", None)}, {target: fact()}, dry_run=True
    )
    assert report["counts"]["reviewed"] == 0

    # 5. An independent reviewer's PASS or BLOCKED on the actual merge commit counts as reviewed.
    record(
        tmp_path,
        target,
        "PASS",
        head=pr_head,
        evaluated_head=merge_sha,
        reviewed_by=("gemini",),
        name="postmerge_pass",
    )
    assert sweep.panel_review_times(
        tmp_path, {target: merge_sha}, {target: {"codex", "claude"}}
    ) == {target: NOW}
    report, _ = go(tmp_path, rows, facts, dry_run=True)
    assert report["counts"]["reviewed"] == 1

    (tmp_path / adversarial.PANEL_ARTIFACT_DIR / "postmerge_pass.json").unlink()
    record(
        tmp_path,
        target,
        "BLOCKED",
        head=pr_head,
        evaluated_head=merge_sha,
        reviewed_by=("gemini",),
        name="postmerge_blocked",
    )
    report, _ = go(tmp_path, rows, facts, dry_run=True)
    assert report["counts"]["reviewed"] == 1


def test_legacy_state_heads_do_not_suppress_merge_commit_review(tmp_path):
    """A pre-fix state file stored headRefOid under `heads`; upgrading must not trust it as a
    merge commit and must backfill merge commits from ADVERSARIAL_TRIGGER_LIVE once."""
    target = f"{R}#1"
    merge_sha = "b" * 40
    rows = {target: ("codex/x", "stranske", merge_sha)}
    facts = {target: fact()}
    sweep.fleet_shapes.save_facts(tmp_path, facts, now=NOW)
    (tmp_path / sweep.STATE_FILE).write_text(
        json.dumps({"listed_through": NOW - 60, "heads": {target: HEAD}, "starts": {}})
    )
    record(tmp_path, target, "PASS", head=HEAD, evaluated_head=HEAD, reviewed_by=("gemini",))

    # If GitHub is down on the upgrade run, legacy heads are ignored and watermark stays unset.
    report, _ = go(tmp_path, rows, facts, github=GitHub(rows, down=True))
    assert report["counts"]["reviewed"] == 0
    assert json.loads((tmp_path / sweep.STATE_FILE).read_text())["listed_through"] is None

    # Once GitHub answers, the sweep backfills from ADVERSARIAL_TRIGGER_LIVE and records merge_commits.
    github = GitHub(rows)
    report, _ = go(tmp_path, rows, facts, github=github)
    assert report["counts"]["reviewed"] == 0
    assert f"merged:{sweep._iso(vcm.ADVERSARIAL_TRIGGER_LIVE)}.." in github.queries[0]
    saved = json.loads((tmp_path / sweep.STATE_FILE).read_text())
    assert saved["merge_commits"] == {target: merge_sha}
    assert saved["branches"] == {target: "codex/x"}


# --- findings of reviews that passed (#2168) ----------------------------------------------------------

DAY = 86400
SOURCE = "import os\n\n\ndef read(path):\n    return open(path).read()\n"
FAULT = "src/x.py:5 leaves the file open. It also reads without an encoding."


def verdict(severity="medium", finding=FAULT):
    """What one reviewer's entry of `by_reviewer` holds: the finding itself, not a list of them."""
    return {
        "blocker": severity != "low",
        "confidence": 0.9,
        "finding": finding,
        "severity": severity,
    }


class Hub:
    """The GitHub commands the filing uses, over one file, one list of open issues and one of endings."""

    def __init__(self, *, main=SOURCE, issues=(), endings=(), down=()):
        self.main, self.issues, self.down = main, list(issues), set(down)
        self.endings, self.made = list(endings), []

    def __call__(self, cmd):
        def said(out, code=0, err=""):
            return SimpleNamespace(returncode=code, stdout=out, stderr=err)

        text = " ".join(cmd)
        if any(word in text for word in self.down):
            return said("", 1, "HTTP 502")
        if cmd[1:3] == ["issue", "create"]:
            self.made.append({"repo": cmd[4], "title": cmd[6], "body": cmd[8], "rest": cmd[9:]})
            return said(f"https://github.com/{cmd[4]}/issues/{100 + len(self.made)}\n")
        if cmd[1:3] == ["issue", "list"]:
            return said(json.dumps([] if "--search" in cmd else self.issues))
        if cmd[1:3] == ["label", "list"]:
            return said(json.dumps([{"name": "priority:normal"}]))
        if cmd[1:3] == ["api", "graphql"]:
            rows = {}
            for number in map(int, re.findall(r"i(\d+):issue", text)):
                merged = self.endings[number - 101] if number - 101 < len(self.endings) else None
                rows[f"i{number}"] = {
                    "state": "OPEN" if merged is None else "CLOSED",
                    "closedAt": f"2026-12-01T00:{number - 100:02d}:00Z",
                    "closedByPullRequestsReferences": {"nodes": [{"merged": bool(merged)}]},
                }
            return said(json.dumps({"data": {"repository": rows}}))
        if "/files" in text:
            return said("src/x.py\ntests/test_x.py\n")
        if "/contents/src/x.py" not in text:
            return said("", 1, "gh: Not Found (HTTP 404)")
        if "ref=HEAD" in text:
            return said("", 1, "gh: Not Found (HTTP 404)") if self.main is None else said(self.main)
        return said(SOURCE)


def store_review(tmp_path, number, *entries, verdict_="PASS", at=NOW):
    key = f"{number:064x}"
    folder = tmp_path / adversarial.PANEL_ARTIFACT_DIR
    folder.mkdir(exist_ok=True)
    result = {
        "verdict": verdict_,
        "blockers": [],
        "by_reviewer": dict(zip(("codex", "gemini"), entries)),
        "evaluated_head": MERGE,
    }
    doc = {"target": f"o/r#{number}", "head": HEAD, "recorded_at": at, "result": result}
    (folder / f"{key}.json").write_text(json.dumps(doc))
    return key


@pytest.fixture
def filing(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    return lambda hub, now=NOW: pass_followups.step(tmp_path, now=now, gh=hub)


def stored(tmp_path):
    items = json.loads((tmp_path / pass_followups.STATE_FILE).read_text())["items"]
    return {item["target"]: item for item in items.values()}


def test_a_medium_finding_on_a_pass_is_filed(tmp_path, filing):
    store_review(tmp_path, 1, verdict(), verdict("low", "src/x.py:1 has an unused import."))
    store_review(tmp_path, 2, verdict("low"))
    hub = Hub()
    report = filing(hub)
    assert [made["title"] for made in hub.made] == [
        f"Adversarial passed-review follow-up: o/r#1 @ {MERGE[:7]}"
    ]
    body = hub.made[0]["body"]
    assert FAULT in body and "unused import" not in body
    assert "The review passed" in body and "BLOCKED" not in body
    assert f"<!-- adversarial-panel-passed:{1:064x} -->" in body
    assert hub.made[0]["rest"] == ["--label", "priority:normal"]
    assert (report["filed_today"], report["waiting"]) == (1, 0)
    assert filing(hub)["filed_today"] == 1 and len(hub.made) == 1, "one issue for each merge"


def test_a_pass_is_not_followed_up_without_passed_findings(tmp_path, monkeypatch):
    """Guards the deliberate break (#2168): PASS follow-ups require `passed_findings` from the sweep step."""
    store_review(tmp_path, 1, verdict(), verdict("low", "src/x.py:1 has an unused import."))
    hub = Hub()
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    doc = json.loads((tmp_path / adversarial.PANEL_ARTIFACT_DIR / f"{1:064x}.json").read_text())
    outcome = {"key": f"{1:064x}", "verdict": "PASS", "result": doc["result"]}
    out = adversarial.file_followup("o/r#1", MERGE, outcome, gh=hub, close_sources=False)
    assert out.get("filed") is False and "nothing to follow up" in str(out.get("reason", ""))
    assert not hub.made


def test_the_sweep_files_and_prints_it(tmp_path, filing):
    store_review(tmp_path, 1, verdict())
    hub = Hub()
    report = sweep.run(state_dir=tmp_path, now=NOW, env={}, gh_json=GitHub({}), followup_gh=hub)
    assert len(hub.made) == 1
    assert sweep.summary_line(report).splitlines()[1] == (
        "findings of passed reviews: filed today 1 of 5, waiting 0, can be filed now 0, left out 0, "
        "dropped as too old 0, repaired 0 of the first 0 closed"
    )


def test_a_dry_run_files_and_writes_nothing(tmp_path, filing):
    store_review(tmp_path, 1, verdict())
    hub = Hub()
    report = pass_followups.step(tmp_path, now=NOW, gh=hub, dry_run=True)
    assert (report["waiting"], report["can_file_now"]) == (1, 1)
    assert not hub.made and not (tmp_path / pass_followups.STATE_FILE).exists()


BLOCKED_TEXT = """## Tasks

- [ ] Reproduce the finding in `src/x.py:5` against current main (a failing test, or a cited code path).
- [ ] Fix it in `src/x.py:5`, with a regression test that fails before the fix; or, if it does not reproduce \
or is intended, write the evidence as a comment on this issue.

## Acceptance criteria

- [ ] Either a regression test in this change, run with `python -m pytest` or `node --test`, fails on the code \
before the fix and passes with it, or a comment on this issue cites the code or the test that shows the finding \
is not a defect.
"""


def test_each_fault_of_a_finding_gets_a_box_and_a_test(tmp_path, filing):
    store_review(tmp_path, 1, verdict())
    hub = Hub()
    filing(hub)
    body = hub.made[0]["body"]
    assert "List every separate fault the finding names in `" in body and "one box for each" in body
    assert "repaired, with a test of its own that fails before the repair" in body
    assert "shown not to be a defect, with the code or the test that proves it" in body
    assert "A repair of only some of them does not close this issue." in body
    outcome = {"key": "k", "verdict": "BLOCKED", "result": {"blockers": [verdict("high")]}}
    blocked = adversarial.followup_body("o/r#1", HEAD, outcome)
    assert blocked.endswith(BLOCKED_TEXT) and "returned BLOCKED" in blocked


@pytest.mark.parametrize(
    ("hub", "finding", "reason"),
    [
        (Hub(main="import os\n"), FAULT, "the code at src/x.py:5 is no longer on main"),
        (Hub(main=None), FAULT, "the code at src/x.py:5 is no longer on main"),
        (
            Hub(issues=[{"number": 7, "body": "see src/x.py:5."}]),
            FAULT,
            "open issue #7 names src/x.py:5",
        ),
        (Hub(), "The reader leaves files open.", "names no file and line"),
        (Hub(), "lib/y.py:5 is wrong", "lib/y.py was not found in the reviewed code"),
        (Hub(), "src/x.py:500 is wrong", "src/x.py:500 is not in the reviewed code"),
    ],
)
def test_a_finding_whose_code_is_gone_is_not_filed(tmp_path, filing, hub, finding, reason):
    store_review(tmp_path, 1, verdict(finding=finding))
    report = filing(hub)
    assert not hub.made and (report["waiting"], report["left_out"]) == (0, 1)
    assert stored(tmp_path)["o/r#1"]["reasons"] == [reason]


def test_a_short_file_name_is_found_among_the_files_of_the_merge(tmp_path, filing):
    store_review(tmp_path, 1, verdict(finding="x.py:5 leaves the file open."))
    hub = Hub(issues=[{"number": 7, "body": "src/x.py:50 is another line"}])
    assert filing(hub)["filed_today"] == 1


def test_what_the_second_reader_files_is_left_out(tmp_path, filing):
    key = store_review(tmp_path, 1, verdict())
    record = adversarial._second_reader_record_path(key, state_dir=tmp_path)
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"second_findings": [verdict("high")]}))
    hub = Hub()
    assert filing(hub)["left_out"] == 1 and not hub.made


@pytest.mark.parametrize("down", ["ref=HEAD", "--state open", "issue create"])
def test_an_unanswered_read_is_neither_gone_nor_filed(tmp_path, filing, down):
    store_review(tmp_path, 1, verdict())
    report = filing(Hub(down=[down]))
    assert (report["waiting"], report["left_out"], report["filed_today"]) == (1, 0, 0)
    assert report["unread"][0].startswith("o/r#1 (") and "could not read" in pass_followups.line(
        report
    )


def test_the_daily_limit_holds_and_drains(tmp_path, filing):
    for number in range(1, 9):
        store_review(
            tmp_path, number, verdict("high" if number == 1 else "medium"), at=NOW + number
        )
    hub = Hub()
    report = filing(hub)
    assert (report["filed_today"], report["waiting"], report["can_file_now"]) == (5, 3, 0)
    order = [re.search(r"#(\d+)", made["title"])[1] for made in hub.made]
    assert order == ["1", "8", "7", "6", "5"], "high before medium, then the newest"
    assert filing(hub, NOW + DAY - 1)["waiting"] == 3
    report = filing(hub, NOW + DAY)
    assert (report["filed_today"], report["waiting"]) == (3, 0) and len(hub.made) == 8


def test_an_old_finding_leaves_the_list_and_is_counted(tmp_path, filing):
    store_review(tmp_path, 1, verdict())
    hub = Hub(down=["ref=HEAD"])
    assert filing(hub)["waiting"] == 1
    hub.down.clear()
    report = filing(hub, NOW + 8 * DAY)
    assert (report["waiting"], report["too_old"]) == (0, 1) and not hub.made
    assert stored(tmp_path)["o/r#1"]["reasons"] == ["not filed: too old"]


def test_filing_slows_down_and_recovers(tmp_path, filing):
    """The limit is one a day while fewer than five of the last ten closed issues were repaired."""

    def after(endings, down=()):
        hub = Hub(endings=endings, down=down)
        items = {
            f"old{n}": {
                "target": f"o/r#{900 + n}",
                "status": "filed",
                "issue": 101 + n,
                "at": 0,
                "seen": 0,
            }
            for n in range(len(endings))
        }
        (tmp_path / pass_followups.STATE_FILE).write_text(json.dumps({"items": items}))
        for number in range(1, 9):
            store_review(tmp_path, number, verdict())
            (tmp_path / adversarial.PASSED_FOLLOWUP_DIR / f"{number:064x}.followup.json").unlink(
                missing_ok=True
            )
        report = filing(hub)
        return report["filed_today"], report["slowed"], report["first_repaired"]

    four, five = [True] * 4 + [False] * 6, [True] * 5 + [False] * 5
    assert after(four) == (1, "filing slowed: 4 of the last 10 repaired", 4)
    assert after(five) == (5, None, 5)
    assert after([True] * 6 + four) == (1, "filing slowed: 4 of the last 10 repaired", 10)
    assert after([False] * 9) == (5, None, 0), "nine say too little"
    unread = "filing slowed: how the filed issues ended could not be read"
    assert after(five, down=["graphql"]) == (1, unread, 0)


def test_a_newer_review_takes_the_place_of_a_waiting_one(tmp_path, filing):
    """Its finding is filed; the seven days still count from the first review."""
    store_review(tmp_path, 1, verdict())
    assert filing(Hub(down=["issue list"]))["waiting"] == 1
    newer = tmp_path / adversarial.PANEL_ARTIFACT_DIR / f"{'b' * 64}.json"
    old = newer.with_name(f"{1:064x}.json")
    newer.write_text(json.dumps({**json.loads(old.read_text()), "recorded_at": NOW + 60}))
    hub = Hub()
    report = filing(hub, NOW + 2 * 3600)
    assert (report["filed_today"], report["left_out"]) == (1, 0) and len(hub.made) == 1
    assert stored(tmp_path)["o/r#1"]["seen"] == NOW


def test_a_deleted_issue_does_not_slow_the_filing_for_good(tmp_path, filing):
    """GitHub answers "not found" for it: it is set aside, and the others are still read."""

    class Deleted(Hub):
        def __call__(self, cmd):
            got = super().__call__(cmd)
            if cmd[1:3] == ["api", "graphql"] and "i101:" in " ".join(cmd):
                answer = json.loads(got.stdout)
                answer["data"]["repository"]["i101"] = None
                answer["errors"] = [{"type": self.kind, "path": ["repository", "i101"]}]
                return SimpleNamespace(returncode=1, stdout=json.dumps(answer), stderr="gh: ...")
            return got

    items = {
        f"old{n}": {"target": f"o/r#{900 + n}", "status": "filed", "issue": n, "at": 0, "seen": 0}
        for n in (101, 102)
    }
    (tmp_path / pass_followups.STATE_FILE).write_text(json.dumps({"items": items}))
    hub = Deleted(endings=[None, True])
    hub.kind = "INTERNAL"  # a fault of the moment is not "gone"
    report = filing(hub)
    assert report["limit"] == 1 and report["first_repaired"] == 1
    assert "gone" not in stored(tmp_path)["o/r#1001"]
    hub.kind = "NOT_FOUND"
    assert filing(hub)["slowed"] is None
    assert stored(tmp_path)["o/r#1001"]["gone"] is True


def test_a_lost_state_file_finds_the_issue_that_was_filed(tmp_path, filing):
    store_review(tmp_path, 1, verdict())
    hub = Hub()
    filing(hub)
    (tmp_path / pass_followups.STATE_FILE).unlink()
    assert filing(hub)["filed_today"] == 1 and len(hub.made) == 1
    assert stored(tmp_path)["o/r#1"]["issue"] == 101


def test_an_empty_list_prints_zeros(tmp_path, filing):
    assert pass_followups.line(filing(Hub())) == (
        "findings of passed reviews: filed today 0 of 5, waiting 0, can be filed now 0, left out 0, "
        "dropped as too old 0, repaired 0 of the first 0 closed"
    )


def test_a_passed_follow_up_is_not_counted_as_a_blocked_one(tmp_path, filing):
    """The value-chain monitor reads `*.followup.json` beside the reviews as BLOCKED ones acted on."""
    store_review(tmp_path, 1, verdict())
    filing(Hub())
    assert not list((tmp_path / adversarial.PANEL_ARTIFACT_DIR).glob("*.followup.json"))


def test_passed_followup_title_does_not_collide_with_durability_or_sweep_searches(tmp_path, filing):
    """Regression (#2269): passed-review titles must not match durability or sweep prefix searches."""
    store_review(tmp_path, 1, verdict())
    hub = Hub()
    filing(hub)
    assert len(hub.made) == 1
    title = hub.made[0]["title"]
    assert title == adversarial.PASSED_FOLLOWUP_TITLE.format(target="o/r#1", short=MERGE[:7])

    durability_phrase = durability_sweep._FOLLOWUP_TITLE_PREFIX.strip().rstrip(":")
    assert durability_phrase == "Adversarial review follow-up"
    assert durability_phrase.lower() not in title.lower()
    assert not title.startswith(durability_sweep._FOLLOWUP_TITLE_PREFIX)
    assert durability_sweep.parse_review_followup_target(title) is None

    assert not title.startswith(sweep.FOLLOWUP_PREFIX)
    assert sweep.FOLLOWUP_PREFIX.lower() not in title.lower()
    open_count = sweep.open_followups(
        lambda _args: {"data": {"search": {"issueCount": 1, "nodes": [{"title": title}]}}}
    )
    assert open_count == 0
