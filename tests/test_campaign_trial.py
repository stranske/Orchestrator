"""The codemod-campaign paired trial (owner decision 2026-12-09, campaign_trial.py).

The detector is validated on the two real fleet campaigns of the 54 days to 2026-12-09 (their repos and
filing times as GitHub recorded them) and on the non-campaign series the 90-day history holds. The screen
is exercised against the REAL claim ledger in a temporary handoff dir, because the race it closes is a
claims fact: the opener skips a target whose `claims.holder` names someone else.

Latched-gate question 4 for every count here: the drained/zero case is rendered and asserted."""

from __future__ import annotations

import fcntl
import json
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

import campaign_trial as ct
import claims
import codemod_lane
import feedback
import lane_hooks as lh
import value_chain_monitor as vcm

FLEET = [
    "stranske/Workflows",
    "stranske/Travel-Plan-Permission",
    "stranske/Trend_Model_Project",
    "stranske/Portable-Alpha-Extension-Model",
    "stranske/Counter_Risk",
    "stranske/Manager-Database",
    "stranske/Inv-Man-Intake",
    "stranske/Pension-Data",
    "stranske/Ready",
    "stranske/trip-planner",
    "stranske/learning-management-system",
    "stranske/Fine-Art-Archive",
    "stranske/Orchestrator",
    "stranske/Doc-Lineage",
    "stranske/Deliverable-Render",
    "stranske/Manager-Mosaic",
    "stranske/Template",
]
FLOOR = (
    "[P2] Raise the Python floor from 3.12 to 3.13 (requires-python, tool targets, lock command)"
)
CI312 = (
    "[P2] CI still tests Python 3.12: move matrix and coverage runtimes to 3.13/3.14 "
    "(not delivered by consumer sync)"
)
NOW = int(datetime(2026, 12, 9, 12, tzinfo=timezone.utc).timestamp())


def _ts(iso: str) -> int:
    return int(
        datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    )


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _issue(repo, number, title, created, *, author="stranske", labels=(), closed=None):
    return {
        "repository": {"nameWithOwner": repo},
        "number": number,
        "title": title,
        "createdAt": created if isinstance(created, str) else _iso(created),
        "closedAt": closed or "0001-01-01T00:00:00Z",
        "labels": [{"name": name} for name in labels],
        "author": {"login": author, "is_bot": False},
    }


def real_campaigns() -> list[dict]:
    """The two campaigns as filed: the floor in all 17 lane-fleet repos within 19 s of 01:16:01Z on
    2026-10-29; the CI-3.12 issue in 15 fleet repos plus stranske/Collab-Admin, from 22:42:26Z on
    2026-10-24 (Workflows and Template were not filed)."""
    rows = []
    start = _ts("2026-10-29T01:16:01Z")
    for i, repo in enumerate(FLEET):
        rows.append(_issue(repo, 1000 + i, FLOOR, start + i))
    start = _ts("2026-10-24T22:42:26Z")
    ci_repos = [r for r in FLEET if r not in ("stranske/Workflows", "stranske/Template")]
    ci_repos.insert(3, "stranske/Collab-Admin")
    for i, repo in enumerate(ci_repos):
        rows.append(_issue(repo, 2000 + i, CI312, start + i))
    return rows


# ---- detector -----------------------------------------------------------------------------------


def test_the_detector_finds_both_real_campaigns_with_their_fleet_repo_counts():
    found = ct.detect(real_campaigns(), fleet_repos=FLEET)["campaigns"]
    by_title = {c["title"]: c for c in found}
    assert set(by_title) == {FLOOR, CI312}
    assert by_title[FLOOR]["repos"] == 17
    assert by_title[CI312]["repos"] == 15
    # A repo outside the lane fleet is counted beside the campaign, never in it.
    assert by_title[CI312]["outside_fleet"] == ["stranske/Collab-Admin"]
    assert by_title[FLOOR]["outside_fleet"] == []


def test_the_history_report_counts_known_and_false_positive_groups():
    rows = real_campaigns() + [
        _issue(r, 3000 + i, "Rename the widget helper everywhere", NOW - 86400 + i)
        for i, r in enumerate(FLEET[:3])
    ]
    report = ct.history_report(rows, ct.KNOWN_CAMPAIGNS)
    assert (report["known_detected"], report["false_positives"]) == (2, 1)
    # An empty history is a measured zero, printed as such.
    empty = ct.history_report([], ct.KNOWN_CAMPAIGNS)
    assert (empty["campaigns"], empty["false_positives"]) == ([], 0)


@pytest.mark.parametrize(
    "title, author, labels",
    [
        (
            "Raise test coverage toward 90% (autopilot round 3, lane B, low blast radius only)",
            "x",
            (),
        ),
        ("perf(ci): reduce Gate p50 toward 10 min", "x", ()),
        ("Weekly dependency refresh failed", "github-actions[bot]", ()),
        ("Weekly dependency refresh failed", "stranske-automation-bot", ()),
        ("Lift coverage in the parser", "x", ("agents:auto-pilot",)),
    ],
)
def test_known_non_campaign_series_are_excluded_by_an_explicit_rule(title, author, labels):
    rows = [
        _issue(r, 10 + i, title, NOW - 3600 + i, author=author, labels=labels)
        for i, r in enumerate(FLEET[:5])
    ]
    got = ct.detect(rows, fleet_repos=FLEET)
    assert got["campaigns"] == []
    assert sum(len(v) for v in got["excluded"].values()) == 1


def test_the_coverage_word_alone_does_not_exclude_a_real_campaign():
    """Regression: a first rule keyed on 'coverage ... campaign' dropped Orchestrator#435's own 6-repo
    '[P2] Ignore tool caches and coverage artifacts (fleet codemod campaign)'."""
    title = "[P2] Ignore tool caches and coverage artifacts (fleet codemod campaign)"
    rows = [_issue(r, 10 + i, title, NOW - 3600 + i) for i, r in enumerate(FLEET[:6])]
    assert [c["repos"] for c in ct.detect(rows, fleet_repos=FLEET)["campaigns"]] == [6]


def test_window_threshold_and_one_issue_per_repo():
    title = "Move to the new lock command"
    two = [_issue(r, i, title, NOW + i) for i, r in enumerate(FLEET[:2])]
    assert ct.detect(two, fleet_repos=FLEET)["campaigns"] == []  # 2 repos: below MIN_REPOS
    late = _issue(FLEET[2], 9, title, NOW + ct.WINDOW_S + 1)  # outside the window: its own cluster
    assert ct.detect(two + [late], fleet_repos=FLEET)["campaigns"] == []
    dup = _issue(FLEET[0], 99, title, NOW + 5)  # a second issue in the same repo counts once
    third = _issue(FLEET[2], 9, title, NOW + 60)
    camp = ct.detect(two + [dup, third], fleet_repos=FLEET)["campaigns"][0]
    assert camp["repos"] == 3 and f"{FLEET[0]}#0" in [m["target"] for m in camp["members"]]


def test_normalise_title_drops_bracket_tags_and_case_only():
    assert ct.normalise_title("[P2]  Raise   the Floor.") == "raise the floor"
    assert ct.normalise_title("[backlog][P1] X") == "x"
    assert ct.normalise_title("Raise the floor (repo A)") != ct.normalise_title("Raise the floor")


# ---- assignment ---------------------------------------------------------------------------------


def test_the_split_is_seeded_balanced_and_repeatable():
    targets = [f"{r}#1" for r in FLEET]
    a = ct.split("ct-x", targets)
    assert a == ct.split("ct-x", list(reversed(targets)))
    assert sum(v == "range" for v in a.values()) == len(targets) // 2
    assert a != ct.split("ct-y", targets)  # another campaign draws its own order


def test_a_late_member_goes_to_the_smaller_arm():
    assert ct.late_arm("ct-x", "o/r#1", {"range": 2, "usual": 3}) == "range"
    assert ct.late_arm("ct-x", "o/r#1", {"range": 4, "usual": 3}) == "usual"
    assert ct.late_arm("ct-x", "o/r#1", {"range": 3, "usual": 3}) in ct.ARMS


# ---- screen against the real claim ledger -------------------------------------------------------


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    import capabilities

    monkeypatch.setenv("HANDOFF_DIR", str(tmp_path / "handoff"))
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv(ct.ENV_FLAG, raising=False)
    cap_path = tmp_path / "ledger" / "capabilities.json"
    capabilities.load(cap_path, create=True)
    monkeypatch.setattr(capabilities, "REG", cap_path)
    monkeypatch.setenv(capabilities.LEDGER_PATH_ENV, str(cap_path))
    conn = ct.connect(tmp_path / "brain.db")
    yield conn
    conn.close()


def _cands(n=4, title="Move to the new lock command", created=None, base=10):
    created = NOW - 600 if created is None else created
    return [
        {
            "repository": r,
            "number": base + i,
            "title": title,
            "labels": ["priority:normal"],
            "createdAt": _iso(created + i),
            "author": "stranske",
        }
        for i, r in enumerate(FLEET[:n])
    ]


class Dispatch:
    def __init__(self, launch=True, error=None):
        self.calls, self.launch, self.error = [], launch, error

    def __call__(self, cid, targets):
        self.calls.append((cid, list(targets)))
        if self.error:
            return {"error": self.error}
        return {"launched": [{"target": t} for t in targets] if self.launch else []}


def _screen(conn, cands, now=NOW, dispatch=None):
    return ct.screen(
        cands, now=now, conn=conn, fleet_repos=FLEET, dispatch_fn=dispatch or Dispatch(launch=False)
    )


def test_the_screen_claims_the_range_half_before_it_returns(ledger):
    """The race: the opener handles candidates only after this call returns. Every range member must
    already read as held by the trial; no usual member may."""
    cands = _cands()
    held_at_dispatch = []

    def dispatch(cid, targets):
        # The lease is already held when the range lane is asked, not only re-taken after it.
        held_at_dispatch.extend((claims.holder(t) or {}).get("agent") for t in targets)
        return {"launched": []}

    out = ct.screen(cands, now=NOW, conn=ledger, fleet_repos=FLEET, dispatch_fn=dispatch)
    assert held_at_dispatch == [ct.TRIAL_AGENT, ct.TRIAL_AGENT]
    rows = ct.members(ledger)
    arms = {m["target"]: m["arm"] for m in rows}
    assert sorted(arms.values()) == ["range", "range", "usual", "usual"]
    for target, arm in arms.items():
        holder = claims.holder(target)
        if arm == "range":
            assert holder and holder["agent"] == ct.TRIAL_AGENT
        else:
            assert holder is None
    assert out["leases"] == 2 and out["new_members"] == 4 and len(out["detected"]) == 1
    # Recorded once: a second round renews before retrying, records nothing new, and releases once
    # MAX_DISPATCH_ATTEMPTS is exhausted with zero launches.
    held_round2 = []

    def dispatch2(cid, targets):
        held_round2.extend((claims.holder(t) or {}).get("agent") for t in targets)
        return {"launched": []}

    again = ct.screen(cands, now=NOW + 900, conn=ledger, fleet_repos=FLEET, dispatch_fn=dispatch2)
    assert held_round2 == [ct.TRIAL_AGENT, ct.TRIAL_AGENT]
    assert (
        again["new_members"] == 0
        and len(ct.members(ledger)) == 4
        and again["released"] == 2
        and again["leases"] == 0
    )


def test_a_lease_nobody_renews_lapses_to_the_opener(ledger):
    """Fail toward motion: if no screen runs (trial module gone, opener hook off), the pid-less claim
    expires on claims' own TTL and the opener takes the issue."""
    _screen(ledger, _cands())
    target = next(m["target"] for m in ct.members(ledger) if m["arm"] == "range")
    path = claims._claims_dir() / claims._slug(target)
    meta = json.loads((path / "meta").read_text())
    meta["ts"] -= claims.CLAIM_TTL_DEFAULT + 1
    (path / "meta").write_text(json.dumps(meta))
    assert claims.holder(target) is None


def test_a_range_member_with_no_pr_after_48h_is_released_and_recorded(ledger):
    _screen(ledger, _cands())
    out = _screen(ledger, _cands(), now=NOW + ct.STALL_S + 60)
    assert (out["stall_due"], out["released"], out["leases"]) == (2, 2, 0)
    stalled = [e for e in ct.events(ledger) if e["event"] == "range_stalled"]
    assert len(stalled) == 2
    for e in stalled:
        assert claims.holder(e["target"]) is None
    # Drained: the next round holds nothing and stalls nothing again.
    after = _screen(ledger, _cands(), now=NOW + ct.STALL_S + 1000)
    assert (after["leases"], after["stall_due"]) == (0, 0)
    assert "leases 0, stall-due 0" in ct.format_screen(after)


@pytest.mark.parametrize("how", ["env", "file"])
def test_the_kill_switch_releases_every_lease(ledger, monkeypatch, how):
    _screen(ledger, _cands())
    if how == "env":
        monkeypatch.setenv(ct.ENV_FLAG, "0")
    else:
        ct.off_file().parent.mkdir(parents=True, exist_ok=True)
        ct.off_file().write_text("owner: flag off\n")
    out = _screen(ledger, _cands(), now=NOW + 60)
    assert out["enabled"] is False and out["released"] == 2
    assert all(claims.holder(m["target"]) is None for m in ct.members(ledger))
    assert "campaign-trial: OFF" in ct.format_screen(out)
    assert sum(e["event"] == "trial_disabled" for e in ct.events(ledger)) == 2


def test_dispatch_is_recorded_and_a_failed_dispatch_keeps_the_lease(ledger):
    ok = Dispatch(launch=True)
    out = _screen(ledger, _cands(), dispatch=ok)
    assert len(ok.calls) == 1 and sorted(out["dispatched"]) == sorted(ok.calls[0][1])
    assert sum(e["event"] == "dispatched" for e in ct.events(ledger)) == 2

    fresh = _cands(title="Bump the formatter pin", created=NOW - 300, base=50)
    bad = Dispatch(error="router: no capacity")
    _screen(ledger, fresh, dispatch=bad)
    failed = [e for e in ct.events(ledger) if e["event"] == "dispatch_failed"]
    assert len(failed) == 2
    for e in failed:
        assert claims.holder(e["target"])["agent"] == ct.TRIAL_AGENT


def test_a_range_member_whose_agent_holds_the_claim_is_not_redispatched(ledger):
    first = Dispatch(launch=False)
    _screen(ledger, _cands(), dispatch=first)
    target = next(m["target"] for m in ct.members(ledger) if m["arm"] == "range")
    claims.release(target, ct.TRIAL_AGENT)
    assert claims.claim(target, "codex")  # the range lane's agent took it
    second = Dispatch(launch=False)
    _screen(ledger, _cands(), now=NOW + 900, dispatch=second)
    assert all(target not in call[1] for call in second.calls)
    assert claims.holder(target)["agent"] == "codex"


def test_a_member_the_opener_already_started_is_in_neither_arm(ledger):
    """A filing burst that straddles an opener round: the started issue is not a candidate."""
    cands = _cands(n=5)
    started = cands.pop(0)
    _screen(ledger, cands)
    targets = {m["target"] for m in ct.members(ledger)}
    assert f"{started['repository']}#{started['number']}" not in targets and len(targets) == 4


def test_only_newly_filed_issues_are_enrolled(ledger):
    """'On the next fleet campaign': an old open group, or one filed before the decision, never is."""
    old = _cands(created=NOW - ct.WINDOW_S - 3600)
    assert _screen(ledger, old)["new_members"] == 0
    before = _cands(created=ct.TRIAL_START_TS - 3600, base=70)
    assert _screen(ledger, before, now=ct.TRIAL_START_TS + 60)["new_members"] == 0
    assert ct.members(ledger) == []


def test_a_late_filed_repo_joins_the_recorded_campaign(ledger):
    cands = _cands(n=4)
    _screen(ledger, cands)
    late = dict(cands[0], repository=FLEET[6], number=77, createdAt=_iso(NOW + 3600))
    _screen(ledger, cands + [late], now=NOW + 3700)
    rows = ct.members(ledger)
    assert len({m["campaign_id"] for m in rows}) == 1 and len(rows) == 5


# ---- campaign document, dispatch, outcome reader -----------------------------------------------

BODY = (
    "## Why\nPython 3.12 is no longer supported.\n\n## Tasks\n- [ ] Set requires-python to >=3.13\n"
    "- [ ] Update tool targets\n\n## Acceptance Criteria\n- [ ] CI green\n"
)


def test_the_campaign_document_passes_the_codemod_lanes_own_validator():
    camp = ct.build_campaign(
        "ct-20261029-abcd", FLOOR, {"stranske/Ready#1": BODY, "stranske/Ready2#2": BODY}
    )
    assert codemod_lane.validate_campaign(camp) == []
    assert camp["rollout"]["pr_strategy"] == "per_repo" and camp["recipe"]["tool"] == "custom"
    assert "Set requires-python" in camp["delegate_prompt"]
    assert "Acceptance" not in camp["delegate_prompt"]


def _body(*tasks: str) -> str:
    return "## Why\nPinned models.\n\n## Tasks\n" + "".join(f"- [ ] {t}\n" for t in tasks)


def test_the_campaign_record_lists_each_repos_own_tasks():
    """ct-20261212-2f6ab962 listed Counter_Risk's three files for six repos: the record was built
    from the first member's body. Each repo's entry and the prompt now carry its own work."""
    bodies = {
        "stranske/Counter_Risk#1313": _body("Update `config/llm_slots.json` to gpt-5.5"),
        "stranske/Ready#764": _body("Update `src/ready/models.py:L9` to claude-sonnet-5-5"),
        "stranske/trip-planner#2144": "No task heading in this body.",
    }
    camp = ct.build_campaign("ct-20261212-2f6ab962", "Move pinned models", bodies)
    assert codemod_lane.validate_campaign(camp) == []
    assert camp["campaign"]["repos"] == [
        "stranske/Counter_Risk",
        "stranske/Ready",
        "stranske/trip-planner",
    ]
    by_issue = {m["issue"]: m for m in camp["members"]}
    assert "llm_slots.json" in by_issue["stranske/Counter_Risk#1313"]["tasks"]
    assert "llm_slots.json" not in by_issue["stranske/Ready#764"]["tasks"]
    assert "src/ready/models.py" in by_issue["stranske/Ready#764"]["tasks"]
    assert by_issue["stranske/trip-planner#2144"]["tasks"] == "No task heading in this body."
    prompt = camp["delegate_prompt"]
    ready = prompt.index("### stranske/Ready#764")
    assert prompt.index("### stranske/Counter_Risk#1313") < prompt.index("llm_slots.json") < ready
    assert "src/ready/models.py" in prompt[ready:]


def test_dispatch_range_writes_every_members_own_tasks_to_the_record(ledger):
    _screen(ledger, _cands(n=6))
    rows = ct.members(ledger)
    rng = sorted(m["target"] for m in rows if m["arm"] == "range")
    cid = rows[0]["campaign_id"]

    def gh(args):
        return {"state": "OPEN", "title": "t", "body": _body(f"fix {args[4]}#{args[2]}")}

    ct.dispatch_range(cid, rng, conn=ledger, gh=gh, plan_fn=_plan_all("codex"), run_fn=lambda d: {})
    record = json.loads(ct.campaign_path(cid).read_text())
    assert [m["issue"] for m in record["members"]] == rng
    for m in record["members"]:
        assert m["tasks"] == f"- [ ] fix {m['issue']}"
        assert m["tasks"] in record["delegate_prompt"]


# ---- 2026-12-12: a launch must survive a later target's failure -------------------------------

OVERFLOW = "OverflowError: Python int too large to convert to SQLite INTEGER"


class ChildKilled(BaseException):
    """The dispatch child dying (timeout SIGKILL, interpreter crash): nothing in it can catch it."""


def _plan_all(agent):
    def plan(**kw):
        items = kw["backlog_payload"]["items"]
        return {
            "eligible": True,
            "decision": {"assignments": [{"target": i["target"], "agent": agent} for i in items]},
        }

    return plan


def _child(conn, run_fn, plan=None):
    """`_default_dispatch` in-process: the CLI's report on a normal exit, `lost` on a dead child.

    The child has its OWN connection to the Brain and closes it when it returns or dies, as a real
    process exit does: a launch it did not commit is rolled back and never reaches `screen`."""
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]

    def dispatch(cid, targets):
        child_conn = ct.connect(Path(db_path))
        try:
            return ct.dispatch_range(
                cid,
                targets,
                conn=child_conn,
                gh=lambda args: {"state": "OPEN", "title": "t", "body": BODY, "labels": []},
                plan_fn=plan or _plan_all("codex"),
                run_fn=run_fn,
                release_fn=lambda t: claims.release(t, ct.TRIAL_AGENT),
            )
        except ChildKilled as exc:
            return {"error": f"exit -9: {exc}", "lost": True}
        except Exception as exc:  # noqa: BLE001 - the CLI's own catch
            return {"launched": [], "error": f"{type(exc).__name__}: {exc}"}
        finally:
            child_conn.close()

    return dispatch


def _launch_is_visible_to_screen(conn, target):
    """The first launch is committed (seen on the screen's own connection) before the next starts."""
    cid = ct.members(conn)[0]["campaign_id"]
    assert ct.dispatched_counts(conn, cid).get(target) == 1


def _launch_first_then(fail):
    """run_fn as dispatcher.run: launches the first target it is given, then `fail(target)`."""
    seen: list[str] = []

    def run(decision):
        target = decision["assignments"][0]["target"]
        seen.append(target)
        if len(seen) > 1:
            fail(target)
        return {"launched": [{"target": target, "agent": "codex", "run_id": f"run-{target}"}]}

    run.seen = seen  # type: ignore[attr-defined]
    return run


def _arm_events(conn, cid):
    out: dict[str, list[str]] = {}
    for e in ct.effective_events(ct.events(conn, cid)):
        out.setdefault(e["target"], []).append(e["event"])
    return out


def test_a_target_launched_before_a_later_target_raises_is_recorded_dispatched(ledger):
    """The 2026-12-12 sequence: the range half launched Counter_Risk#1313, then raised an
    OverflowError recording Deliverable-Render#208's decision; the trial recorded all six
    `dispatch_failed`. Now the launch stands, the raise belongs to its own target, and the targets
    after it are still tried."""

    def overflow_on_second(target):
        if len(run.seen) == 2:
            _launch_is_visible_to_screen(ledger, run.seen[0])
            raise OverflowError("Python int too large to convert to SQLite INTEGER")

    run = _launch_first_then(overflow_on_second)
    out = ct.screen(
        _cands(n=13), now=NOW, conn=ledger, fleet_repos=FLEET, dispatch_fn=_child(ledger, run)
    )
    rows = ct.members(ledger)
    cid = rows[0]["campaign_id"]
    rng = sorted(m["target"] for m in rows if m["arm"] == "range")
    assert len(rng) == 6 and run.seen == rng  # every range target tried, in order
    first, second, rest = rng[0], rng[1], rng[2:]
    ev = _arm_events(ledger, cid)
    assert ev[first] == ["dispatched"]
    assert ev[second] == ["dispatch_failed"]
    assert all(ev[t] == ["dispatched"] for t in rest)
    failed = [e for e in ct.events(ledger, cid) if e["event"] == "dispatch_failed"]
    assert len(failed) == 1 and OVERFLOW in json.loads(failed[0]["detail"])
    launch_rows = [e for e in ct.events(ledger, cid) if e["event"] == "dispatched"]
    assert len(launch_rows) == 5  # each launch recorded once, by the child, as it happened
    assert all(json.loads(e["detail"])["recorded_by"] == "dispatch" for e in launch_rows)
    assert sorted(out["dispatched"]) == [first, *rest]
    arms = ct.compare(
        [{"target": t, "arm": "range", "events": ev[t]} for t in rng], now=NOW, first_ts=NOW
    )["arms"]["range"]
    assert (arms["dispatched"], arms["dispatch_failed"], arms["dispatch_unknown"]) == (5, 1, 0)


def test_a_dead_dispatch_child_leaves_its_launches_on_record_and_the_rest_unknown(ledger):
    """The child dies after launching target 1 (its report lost, as the 2026-12-12 exit 1 was). The
    launch it committed stands; a target a live agent claim shows started is reconciled; the rest
    are `dispatch_unknown`, and no target is called failed on a report nobody received."""

    def killed(target):
        _launch_is_visible_to_screen(ledger, run.seen[0])
        raise ChildKilled("dispatch timed out after 300s")

    run = _launch_first_then(killed)
    evidence = {}

    def launch_fn(target, since):
        return evidence.get(target)

    cands = _cands(n=13)
    detected = ct.detect([ct._candidate_issue(c) for c in cands], fleet_repos=FLEET)["campaigns"][0]
    rng = sorted(
        t
        for t, arm in ct.split(
            detected["campaign_id"], [m["target"] for m in detected["members"]]
        ).items()
        if arm == "range"
    )
    evidence[rng[3]] = {"agent": "codex", "run_id": "run-x", "started_ts": NOW + 5}
    out = ct.screen(
        cands,
        now=NOW,
        conn=ledger,
        fleet_repos=FLEET,
        dispatch_fn=_child(ledger, run),
        launch_fn=launch_fn,
    )
    cid = detected["campaign_id"]
    ev = _arm_events(ledger, cid)
    assert ev[rng[0]] == ["dispatched"] and ev[rng[3]] == ["dispatched"]
    unknown = [t for t in rng if ev[t] == ["dispatch_unknown"]]
    assert unknown == [rng[1], rng[2], rng[4], rng[5]]
    assert not any("dispatch_failed" in evs for evs in ev.values())
    reconciled = next(
        json.loads(e["detail"])
        for e in ct.events(ledger, cid)
        if e["target"] == rng[3] and e["event"] == "dispatched"
    )
    assert reconciled["reconciled"]["run_id"] == "run-x"
    assert sorted(out["dispatched"]) == [rng[0], rng[3]]
    # Unknown counts as an attempt: the second unknown round releases toward the opener.
    again = ct.screen(
        cands,
        now=NOW + 900,
        conn=ledger,
        fleet_repos=FLEET,
        dispatch_fn=lambda cid, targets: {"error": "exit -9", "lost": True},
        launch_fn=lambda t, since: None,
    )
    assert again["released"] == 4
    assert all(claims.holder(t) is None for t in unknown)


def test_classify_dispatch_names_failed_only_when_the_child_says_so():
    targets = ["r/A#1", "r/B#2", "r/C#3"]
    none = lambda t: None  # noqa: E731
    reported = ct.classify_dispatch(
        "c",
        targets,
        {
            "launched": [{"target": "r/A#1", "agent": "codex"}],
            "failed": [{"target": "r/B#2", "error": OVERFLOW}],
            "skipped": [{"target": "r/C#3", "reason": "unknown agent / unbuildable"}],
        },
        recorded_at_launch=set(),
        launch_fn=none,
    )
    assert reported == {
        "r/A#1": ("dispatched", {"cid": "c", "agent": "codex"}),
        "r/B#2": ("dispatch_failed", OVERFLOW),
        "r/C#3": ("dispatch_blocked", "unknown agent / unbuildable"),
    }
    before_launch = ct.classify_dispatch(
        "c",
        targets,
        {"launched": [], "error": "ValueError: campaign invalid"},
        recorded_at_launch=set(),
        launch_fn=none,
    )
    assert {e for e, _ in before_launch.values()} == {"dispatch_failed"}
    lost = ct.classify_dispatch(
        "c",
        targets,
        {"error": "exit 1: OverflowError", "lost": True},
        recorded_at_launch={"r/A#1"},
        launch_fn=none,
    )
    assert lost == {
        "r/A#1": ("dispatched", None),
        "r/B#2": ("dispatch_unknown", "exit 1: OverflowError"),
        "r/C#3": ("dispatch_unknown", "exit 1: OverflowError"),
    }


def test_the_dispatch_child_report_is_lost_only_when_it_did_not_arrive(monkeypatch):
    class Done:
        def __init__(self, rc, out, err=""):
            self.returncode, self.stdout, self.stderr = rc, out, err

    replies = iter(
        [
            Done(1, "", "Traceback ...\nOverflowError: Python int too large"),
            Done(0, 'note: warming up\n{"launched": [{"target": "r/A#1"}]}\n'),
            Done(0, '{"launched": [], "error": "ValueError: campaign invalid"}'),
            Done(0, "not json"),
            Done(0, ""),
            Done(0, "  \n"),
        ]
    )
    monkeypatch.setattr(ct.subprocess, "run", lambda *a, **k: next(replies))
    died = ct._default_dispatch("c", ["r/A#1"])
    assert died["lost"] is True and "OverflowError" in died["error"]
    assert ct._default_dispatch("c", ["r/A#1"]) == {"launched": [{"target": "r/A#1"}]}
    assert "lost" not in ct._default_dispatch("c", ["r/A#1"])
    assert ct._default_dispatch("c", ["r/A#1"])["lost"] is True  # not json
    empty = ct._default_dispatch("c", ["r/A#1"])
    assert empty["lost"] is True  # exit 0, nothing printed
    assert ct._default_dispatch("c", ["r/A#1"])["lost"] is True  # exit 0, whitespace only
    live = {"r/A#1": {"agent": "codex", "run_id": "run-a", "started_ts": NOW}}
    seen = ct.classify_dispatch(
        "c", ["r/A#1", "r/B#2"], empty, recorded_at_launch=set(), launch_fn=live.get
    )
    assert seen["r/A#1"][0] == "dispatched" and seen["r/B#2"][0] == "dispatch_unknown"

    def timeout(*a, **k):
        raise ct.subprocess.TimeoutExpired("x", 300)

    monkeypatch.setattr(ct.subprocess, "run", timeout)
    assert ct._default_dispatch("c", ["r/A#1"])["lost"] is True


def test_launch_evidence_is_a_live_codemod_claim_stamped_by_the_spawn(ledger):
    import os

    target = "stranske/Ready#764"
    assert ct._default_launch_evidence(target, NOW) is None
    assert claims.claim(target, ct.TRIAL_AGENT, pid=0)
    assert ct._default_launch_evidence(target, NOW) is None  # the trial's own lease
    claims.release(target, ct.TRIAL_AGENT)
    assert claims.claim(target, "codex")
    assert ct._default_launch_evidence(target, NOW) is None  # router claim, nothing spawned yet
    claims.update_metadata(
        target, "codex", pid=os.getpid(), run_id="run-1", task_type="codemod", started_ts=NOW + 3
    )
    assert ct._default_launch_evidence(target, NOW) == {
        "agent": "codex",
        "run_id": "run-1",
        "started_ts": NOW + 3,
    }
    assert ct._default_launch_evidence(target, NOW + 10) is None  # started before this attempt
    claims.update_metadata(target, "codex", task_type="mechanical")
    assert ct._default_launch_evidence(target, NOW) is None  # the opener's own start


def test_a_correcting_event_supersedes_the_row_it_names_and_the_table_keeps_both(ledger):
    """Counter_Risk#1313 launched at 21:47:26Z on 2026-12-12 and was recorded `dispatch_failed`
    at the screen's 21:46:37Z. A later row naming that one corrects what every reader sees."""
    cid, cr, dr = (
        "ct-20261212-2f6ab962",
        "stranske/Counter_Risk#1313",
        "stranske/Deliverable-Render#208",
    )
    for t in (cr, dr):
        ct.record_event(ledger, cid, t, "dispatch_failed", 1797111997, "exit 1: OverflowError")
        ct.record_event(ledger, cid, t, "dispatch_blocked", 1797112957, ["no assignment"])
        ct.record_event(ledger, cid, t, "released", 1797112957, "dispatch_exhausted")
    ct.record_event(
        ledger,
        cid,
        cr,
        "dispatched",
        1797112046,
        {"corrects": {"event": "dispatch_failed", "ts": 1797111997}, "run_id": "r"},
    )
    raw = ct.events(ledger, cid)
    assert len(raw) == 7  # append-only: nothing rewritten
    for t in (cr, dr):
        ledger.execute(
            "INSERT INTO campaign_trial_members VALUES (?,?,?,?,?,?,?,?,?)",
            (cid, t, "range", "k", "Move pinned models", NOW, NOW, "s", NOW),
        )
    got = ct.read(
        cid,
        conn=ledger,
        now=NOW,
        outcome_fn=lambda target, filed: {"target": target, "closed": True, "hours_to_close": 1.0},
    )["campaigns"][0]
    ev = {m["target"]: m["events"] for m in got["members"]}
    assert ev[cr] == ["dispatched", "dispatch_blocked", "released"]
    assert ev[dr] == ["dispatch_failed", "dispatch_blocked", "released"]
    arm = got["arms"]["range"]
    assert (arm["dispatched"], arm["never_dispatched"], arm["dispatch_failed"]) == (1, 1, 1)


@pytest.mark.parametrize(
    "ts", ["1797111997x", "²", "１７", "9" * 5000, None, True, 1.5, -1, {"x": 1}]
)
def test_a_malformed_correction_is_ignored_and_reported_never_raised(ledger, capsys, ts):
    """A correction row is free JSON. One without an exact integer ts must not stop a screen (the
    kill switch releases leases there) or a read: it is reported, and the row stays effective."""
    cid, cr = "ct-20261212-2f6ab962", "stranske/Counter_Risk#1313"
    bad = {"corrects": {"event": "dispatch_failed", "ts": ts}}
    good = {"corrects": {"event": "dispatch_blocked", "ts": 300}}
    ct.record_event(ledger, cid, cr, "dispatch_failed", 100, "exit 1")
    ct.record_event(ledger, cid, cr, "dispatched", 200, bad)
    ct.record_event(ledger, cid, cr, "dispatch_blocked", 300, ["no assignment"])
    ct.record_event(ledger, cid, cr, "released", 400, good)
    names = [e["event"] for e in ct.effective_events(ct.events(ledger, cid))]
    # The malformed one leaves dispatch_failed effective; the valid one still removes its row.
    assert names == ["dispatch_failed", "dispatched", "released"]
    assert "ignored 1 invalid correction" in capsys.readouterr().err


def test_a_detail_nested_past_the_stack_is_not_a_correction(ledger):
    """`json.loads` raises RecursionError, not ValueError, on deeply nested JSON."""
    cid, cr = "ct-20261212-2f6ab962", "stranske/Counter_Risk#1313"
    ct.record_event(ledger, cid, cr, "dispatch_failed", 100, "exit 1")
    deep = "[" * 200_000 + "]" * 200_000
    ledger.execute(
        "INSERT INTO campaign_trial_events VALUES (?,?,?,?,?)", (cid, cr, "dispatched", 200, deep)
    )
    names = [e["event"] for e in ct.effective_events(ct.events(ledger, cid))]
    assert names == ["dispatch_failed", "dispatched"]


def test_dispatch_range_plans_launches_and_tags_only_range_members(ledger, tmp_path):
    _screen(ledger, _cands())
    rows = ct.members(ledger)
    rng = sorted(m["target"] for m in rows if m["arm"] == "range")
    usual = next(m["target"] for m in rows if m["arm"] == "usual")
    cid = rows[0]["campaign_id"]
    issue = {"state": "OPEN", "title": "t", "body": BODY, "labels": []}
    planned = {}

    def plan(**kw):
        planned.update(kw)
        items = kw["backlog_payload"]["items"]
        return {
            "eligible": True,
            "decision": {"assignments": [{"target": i["target"], "agent": "codex"} for i in items]},
        }

    launched = ct.dispatch_range(
        cid,
        rng,
        conn=ledger,
        gh=lambda args: issue,
        plan_fn=plan,
        run_fn=lambda d: {
            "launched": [{"target": a["target"], "agent": a["agent"]} for a in d["assignments"]]
        },
    )
    assert [row["target"] for row in launched["launched"]] == rng
    assert planned["dry_run"] is False and planned["task_types"] == {"codemod"}
    assert json.loads(ct.campaign_path(cid).read_text())["campaign"]["repos"] == sorted(
        t.rsplit("#", 1)[0] for t in rng
    )
    with pytest.raises(ValueError, match="not range members"):
        ct.dispatch_range(cid, [usual], conn=ledger, gh=lambda args: issue, plan_fn=plan)


def test_dispatch_range_records_the_range_lanes_own_invocation(ledger, monkeypatch):
    """The switch review counts range-lane-rollout invocations: a campaign range dispatch is one."""
    import capabilities

    beats = []
    monkeypatch.setattr(
        capabilities, "production_heartbeat", lambda cap, ev, **kw: beats.append((cap, ev))
    )
    _screen(ledger, _cands())
    rows = ct.members(ledger)
    rng = sorted(m["target"] for m in rows if m["arm"] == "range")
    cid = rows[0]["campaign_id"]
    issue = {"state": "OPEN", "title": "t", "body": BODY, "labels": []}

    def plan(**kw):
        items = kw["backlog_payload"]["items"]
        return {
            "eligible": True,
            "decision": {"assignments": [{"target": i["target"], "agent": "codex"} for i in items]},
        }

    ct.dispatch_range(
        cid,
        rng,
        conn=ledger,
        gh=lambda args: issue,
        plan_fn=plan,
        run_fn=lambda d: {
            "launched": [{"target": a["target"], "agent": a["agent"]} for a in d["assignments"]]
        },
    )
    assert beats.count(("range-lane-rollout", "invocation")) == 1
    assert beats.count(("range-lane-rollout", "success")) == 1
    assert ("codemod-campaign", "invocation") in beats
    beats.clear()
    ct.dispatch_range(
        cid, rng, conn=ledger, gh=lambda args: issue, plan_fn=plan, run_fn=lambda d: {}
    )
    assert ("range-lane-rollout", "invocation") in beats
    assert ("range-lane-rollout", "success") not in beats


def test_dispatch_range_writes_heartbeats_to_ledger_without_env_gate(ledger, monkeypatch):
    """opener-core runs campaign_trial without ORCH_CAPABILITY_HEARTBEATS=1.

    A launched dispatch_range must still write invocation heartbeats for codemod-campaign and
    range-lane-rollout (plus success for range-lane-rollout) to capabilities.REG, while non-launch
    production_heartbeat calls remain gated on ORCH_CAPABILITY_HEARTBEATS == '1'.
    """
    import capabilities

    monkeypatch.delenv("ORCH_CAPABILITY_HEARTBEATS", raising=False)

    # Non-launch production_heartbeat paths remain inert without ORCH_CAPABILITY_HEARTBEATS=1.
    assert (
        capabilities.production_heartbeat(ct.CAPABILITY_ID, "invocation", ref="non-launch") is False
    )
    assert (
        capabilities.production_heartbeat(ct.RANGE_CAPABILITY_ID, "invocation", ref="non-launch")
        is False
    )

    # Preview screen (apply=False) emits no heartbeats.
    ct.screen(_cands(), now=NOW, conn=ledger, fleet_repos=FLEET, apply=False)
    before = capabilities.load(capabilities.REG, create=False)
    for cap_id in (ct.CAPABILITY_ID, ct.RANGE_CAPABILITY_ID):
        assert [
            e
            for e in before[cap_id].get("event_history") or []
            if e.get("ref") == "non-launch" or str(e.get("ref") or "").startswith("campaign-trial:")
        ] == []

    _screen(ledger, _cands())
    rows = ct.members(ledger)
    rng = sorted(m["target"] for m in rows if m["arm"] == "range")
    cid = rows[0]["campaign_id"]
    expected_ref = f"campaign-trial:{cid}"
    issue = {"state": "OPEN", "title": "t", "body": BODY, "labels": []}

    def plan(**kw):
        items = kw["backlog_payload"]["items"]
        return {
            "eligible": True,
            "decision": {"assignments": [{"target": i["target"], "agent": "codex"} for i in items]},
        }

    launched = ct.dispatch_range(
        cid,
        rng,
        conn=ledger,
        gh=lambda args: issue,
        plan_fn=plan,
        run_fn=lambda d: {
            "launched": [{"target": a["target"], "agent": a["agent"]} for a in d["assignments"]]
        },
    )
    assert len(launched["launched"]) == len(rng) > 0

    after = capabilities.load(capabilities.REG, create=False)
    cm_events = [
        e
        for e in after[ct.CAPABILITY_ID].get("event_history") or []
        if e.get("ref") == expected_ref
    ]
    rl_events = [
        e
        for e in after[ct.RANGE_CAPABILITY_ID].get("event_history") or []
        if e.get("ref") == expected_ref
    ]
    assert [e["type"] for e in cm_events] == ["invocation"]
    assert cm_events[0]["metadata"] == {"source": "campaign_trial", "dispatched": len(rng)}
    assert [e["type"] for e in rl_events] == ["invocation", "success"]
    assert rl_events[0]["metadata"] == {
        "source": "campaign_trial",
        "assignment_count": len(rng),
        "dispatched": len(rng),
    }
    assert rl_events[1]["metadata"] == {
        "source": "campaign_trial",
        "assignment_count": len(rng),
        "dispatched": len(rng),
    }

    # Inventory summary (the backing call for `capabilities.py --json inventory`) reflects both.
    inv = capabilities.summary(capabilities.REG, create=False)["capabilities"]
    assert inv[ct.CAPABILITY_ID]["last_invocation"] is not None
    assert inv[ct.RANGE_CAPABILITY_ID]["last_invocation"] is not None
    assert inv[ct.RANGE_CAPABILITY_ID]["last_success"] is not None

    # Non-launch production_heartbeat calls still stay gated after the dispatch.
    assert (
        capabilities.production_heartbeat(ct.RANGE_CAPABILITY_ID, "invocation", ref="still-gated")
        is False
    )


def test_dispatch_range_zero_launch_heartbeats_require_env_gate(ledger, monkeypatch):
    import capabilities

    _screen(ledger, _cands())
    member = next(m for m in ct.members(ledger) if m["arm"] == "range")
    cid, target = member["campaign_id"], member["target"]
    issue = {"state": "OPEN", "title": "t", "body": BODY, "labels": []}
    cap_ids = (ct.CAPABILITY_ID, ct.RANGE_CAPABILITY_ID)

    def dispatch_event_types():
        result = ct.dispatch_range(
            cid,
            [target],
            conn=ledger,
            gh=lambda args: issue,
            plan_fn=lambda **kw: {
                "eligible": True,
                "decision": {"assignments": [{"target": target, "agent": "codex"}]},
            },
            run_fn=lambda d: {"launched": []},
        )
        assert result["launched"] == []
        assert result["skipped"] == [{"target": target, "reason": "not_launched"}]
        caps = capabilities.load(capabilities.REG, create=False)
        return {
            cap_id: [
                event["type"]
                for event in caps[cap_id].get("event_history") or []
                if event.get("ref") == f"campaign-trial:{cid}"
            ]
            for cap_id in cap_ids
        }

    monkeypatch.delenv("ORCH_CAPABILITY_HEARTBEATS", raising=False)
    assert dispatch_event_types() == {cap_id: [] for cap_id in cap_ids}

    monkeypatch.setenv("ORCH_CAPABILITY_HEARTBEATS", "1")
    assert dispatch_event_types() == {cap_id: ["invocation"] for cap_id in cap_ids}


def _gh_outcome(closed_after_h, prs, cited):
    def gh(args):
        if args[:2] == ["issue", "view"]:
            closed = None if closed_after_h is None else _iso(NOW + int(closed_after_h * 3600))
            return {
                "state": "CLOSED" if closed else "OPEN",
                "createdAt": _iso(NOW),
                "closedAt": closed,
            }
        if args[:2] == ["pr", "list"]:
            return prs
        return cited

    return gh


def test_member_outcome_reads_hours_rounds_repairs_and_closed_unmerged():
    prs = [
        {"number": 5, "state": "MERGED", "closingIssuesReferences": [{"number": 12}]},
        {"number": 4, "state": "CLOSED", "closingIssuesReferences": [{"number": 12}]},
        {"number": 3, "state": "MERGED", "closingIssuesReferences": [{"number": 99}]},
    ]
    cited = [
        {"number": 20, "createdAt": _iso(NOW + 10), "body": "Follow-up to #12: lock file"},
        {"number": 21, "createdAt": _iso(NOW + 10), "body": "unrelated #123"},
        {"number": 12, "createdAt": _iso(NOW), "body": "#12 itself"},
    ]
    seen = []
    got = ct.member_outcome(
        "o/r#12",
        NOW,
        gh=_gh_outcome(2.5, prs, cited),
        rounds_fn=lambda targets: seen.append(targets) or 3,
    )
    assert got["hours_to_close"] == 2.5 and got["closed"] is True
    assert (got["linked_prs"], got["closed_unmerged"], got["repairs"], got["rounds"]) == (
        2,
        1,
        1,
        3,
    )
    assert seen == [["o/r#12", "o/r#5", "o/r#4"]]


def test_an_unreadable_outcome_is_none_never_zero():
    def gh(args):
        raise RuntimeError("rate limited")

    got = ct.member_outcome("o/r#12", NOW, gh=gh, rounds_fn=lambda t: 0)
    assert got["hours_to_close"] is None and got["repairs"] is None and got["rounds"] is None


def test_the_comparison_prints_both_arms_and_its_completion_condition(ledger):
    _screen(ledger, _cands())
    hours = iter([1.0, 3.0, 10.0, 30.0])

    def outcome(target, filed):
        return {
            "target": target,
            "closed": True,
            "hours_to_close": next(hours),
            "rounds": 2,
            "repairs": 0,
            "closed_unmerged": 0,
        }

    result = ct.read(conn=ledger, now=NOW + 86400, outcome_fn=outcome)
    camp = result["campaigns"][0]
    assert camp["complete"] and camp["completion"] == "all closed"
    for arm in ct.ARMS:
        assert camp["arms"][arm]["issues"] == 2
        assert camp["arms"][arm]["rounds_per_issue"] == 2.0
    text = ct.format_read(result)
    assert "range: 2 issues, 2 closed; median hours to close" in text
    assert "usual: 2 issues" in text and "repairs 0; closed-unmerged PRs 0" in text


def test_an_open_member_keeps_the_read_pending_until_30_days():
    rows = [
        {
            "arm": "range",
            "closed": False,
            "hours_to_close": None,
            "rounds": 1,
            "repairs": 0,
            "closed_unmerged": 0,
        },
        {
            "arm": "usual",
            "closed": True,
            "hours_to_close": 2.0,
            "rounds": 1,
            "repairs": 0,
            "closed_unmerged": 0,
        },
    ]
    assert ct.compare(rows, now=NOW + 86400, first_ts=NOW)["completion"] == "pending"
    late = ct.compare(rows, now=NOW + ct.READ_AFTER_S, first_ts=NOW)
    assert (
        late["completion"] == "30 days" and late["arms"]["range"]["median_hours_to_close"] is None
    )


def test_the_read_says_no_campaign_arrived_only_after_the_stop_rule(ledger):
    assert ct.read(conn=ledger, now=NOW)["status"] == "waiting for a campaign"
    after = ct._ts(ct.STOP_RULE + "T00:00:01")
    assert ct.read(conn=ledger, now=after)["status"] == "no campaign arrived"


# ---- the value-chain row and the own-situation table -------------------------------------------


def test_value_chain_counts_read_only_with_zero_none_and_counts(tmp_path, ledger):
    bare = tmp_path / "bare.db"
    sqlite3.connect(str(bare)).close()
    assert ct.value_chain_counts(bare, now=NOW, window_s=86400) == {
        "screen_runs": 0,
        "detected": 0,
        "dispatched": 0,
        "range": 0,
        "usual": 0,
        "range_members": [],
        "launched": 0,
        "pushed": 0,
        "launch_run_ids": {},
    }
    assert ct.value_chain_counts(tmp_path / "missing" / "x.db", now=NOW, window_s=86400) is None
    _screen(ledger, _cands(), dispatch=Dispatch(launch=True))
    got = ct.value_chain_counts(tmp_path / "brain.db", now=NOW + 10, window_s=86400)
    head = {k: got[k] for k in ("screen_runs", "detected", "dispatched", "range", "usual")}
    assert head == {"screen_runs": 1, "detected": 1, "dispatched": 1, "range": 2, "usual": 2}
    assert len(got["range_members"]) == 2 and got["launched"] == 2
    # Demand comes from fleet_issues, never from campaign_trial_members.
    assert vcm.situation_count("codemod-campaign", {"campaign_trial": got}) is None
    assert vcm.situation_count("codemod-campaign", {"fleet_issues": None}) is None
    assert vcm.situation_count("codemod-campaign", {"fleet_issues": []}) == 0


def test_the_own_situation_row_names_each_missing_step(tmp_path, ledger):
    bare = tmp_path / "bare.db"
    sqlite3.connect(str(bare)).close()
    assert lh._codemod_campaign_situation(bare, NOW)["stops_at"] == "no_screen"
    assert lh._codemod_campaign_situation(tmp_path / "nope" / "x.db", NOW)["stops_at"] == (
        "unmeasured"
    )
    _screen(ledger, [], now=NOW)
    assert lh._codemod_campaign_situation(tmp_path / "brain.db", NOW + 1)["stops_at"] == (
        "no_campaign"
    )
    _screen(ledger, _cands(), now=NOW + 2)
    assert lh._codemod_campaign_situation(tmp_path / "brain.db", NOW + 5)["stops_at"] == (
        "not_dispatched"
    )
    _screen(
        ledger,
        _cands(title="Bump the formatter pin", base=50),
        now=NOW + 3,
        dispatch=Dispatch(launch=True),
    )
    row = lh._codemod_campaign_situation(tmp_path / "brain.db", NOW + 5)
    assert row["stops_at"] == "" and row["counts"]["campaigns detected"] == 2
    assert row["counts"]["screen runs"] == 3


def test_the_brain_schema_and_the_modules_ddl_agree(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "f.db")
    with feedback._conn() as a:
        mine = sqlite3.connect(str(tmp_path / "m.db"))
        mine.execute(ct.MEMBERS_DDL)
        mine.execute(ct.EVENTS_DDL)
        mine.execute(ct.SCREENS_DDL)
        for table in ("campaign_trial_members", "campaign_trial_events", "campaign_trial_screens"):
            cols = [r[1:3] for r in a.execute(f"PRAGMA table_info({table})")]
            assert cols == [r[1:3] for r in mine.execute(f"PRAGMA table_info({table})")]
        mine.close()


# ---- issue #1655 regressions: demand measurement, dispatch attempts, compare reporting ---------


def test_value_chain_demand_reads_fleet_issues_even_when_screen_never_ran(tmp_path, ledger):
    """§6 demand-from-invocations regression: a filed fleet campaign in inputs['fleet_issues']
    must be counted as demand even when screen() has never run (empty Brain tables)."""
    got = ct.value_chain_counts(tmp_path / "brain.db", now=NOW, window_s=vcm.WINDOW_DAYS * 86400)
    assert got["screen_runs"] == 0
    assert got["detected"] == 0
    # GraphQL fleet_issues shape: repository string, labels.nodes, author.__typename
    fleet_campaign = [
        {
            "repository": repo,
            "number": 100 + i,
            "title": FLOOR,
            "createdAt": _iso(NOW - 3600 + i),
            "state": "OPEN",
            "body": "tasks",
            "labels": {"nodes": [{"name": "priority:normal"}]},
            "author": {"login": "stranske", "__typename": "User"},
            "in_window": True,
        }
        for i, repo in enumerate(FLEET[:4])
    ]
    # Old open campaign outside the monitor's window must not inflate current demand.
    old_open = [
        {
            "repository": repo,
            "number": 200 + i,
            "title": CI312,
            "createdAt": _iso(NOW - 60 * 86400 + i),
            "state": "OPEN",
            "body": "old",
            "labels": {"nodes": []},
            "author": {"login": "stranske", "__typename": "User"},
            "in_window": False,
        }
        for i, repo in enumerate(FLEET[:4])
    ]
    # GraphQL Bot author (no "[bot]" suffix in login) must still be excluded.
    bot_series = [
        {
            "repository": repo,
            "number": 300 + i,
            "title": "Weekly dependency refresh failed",
            "createdAt": _iso(NOW - 1800 + i),
            "state": "OPEN",
            "body": "bot",
            "labels": {"nodes": []},
            "author": {"login": "github-actions", "__typename": "Bot"},
            "in_window": True,
        }
        for i, repo in enumerate(FLEET[:4])
    ]
    inputs = {"fleet_issues": fleet_campaign + old_open + bot_series, "campaign_trial": got}
    assert vcm.situation_count("codemod-campaign", inputs) == 1
    assert vcm.situation_count("codemod-campaign", {"fleet_issues": [], "campaign_trial": got}) == 0
    assert (
        vcm.situation_count("codemod-campaign", {"fleet_issues": None, "campaign_trial": got})
        is None
    )

    ledger_path = tmp_path / "capabilities.json"
    vcm.capabilities.register(vcm.CODEMOD_CAMPAIGN_CAPABILITY, {"status": "wired"}, ledger_path)
    rep = vcm.report(now=NOW, path=ledger_path, env={}, inputs={**inputs, "edges": []})
    row = next(r for r in rep["rows"] if r["capability"] == vcm.CODEMOD_CAMPAIGN_CAPABILITY)
    assert row["situation_count"] == 1
    assert row["offered"] == 0
    assert row["invocation_count"] == 0
    assert row["first_break"] == "not_offered"
    assert row["detector_blocker"] == "no_screen"
    line = next(x for x in vcm.format_lines(rep) if "codemod-campaign:" in x)
    assert "blocker no_screen" in line

    # Once detected (offered=1) but not dispatched (invocation_count=0), first_break is not_invoked.
    detected_only = {**got, "screen_runs": 1, "detected": 1}
    rep2 = vcm.report(
        now=NOW,
        path=ledger_path,
        env={},
        inputs={**inputs, "campaign_trial": detected_only, "edges": []},
    )
    row2 = next(r for r in rep2["rows"] if r["capability"] == vcm.CODEMOD_CAMPAIGN_CAPABILITY)
    assert row2["situation_count"] == 1 and row2["offered"] == 1 and row2["invocation_count"] == 0
    assert row2["first_break"] == "not_invoked"
    assert "detector_blocker" not in row2


def test_demand_counts_only_campaigns_the_live_surface_could_offer(tmp_path, ledger):
    """2026-12-10: the row read `demand 5; offered 0; first_break not_offered` while all five
    campaigns were filed 2026-09-24..10-29, before the detector existed (TRIAL_START_TS). A
    90-day demand window against a surface live since 12-09 is a population mismatch no wiring
    can clear. Demand is now what the screen could enrol (the screen's own boundary); the
    pre-surface campaigns print beside it, so they stay visible but never read as a wiring break."""
    now = int(datetime(2026, 12, 10, 12, tzinfo=timezone.utc).timestamp())
    pre = [dict(i, in_window=True) for i in real_campaigns()]  # filed 10-24 and 10-29
    got = ct.value_chain_counts(tmp_path / "brain.db", now=now, window_s=vcm.WINDOW_DAYS * 86400)
    got = {**got, "screen_runs": 5}
    inputs = {"fleet_issues": pre, "campaign_trial": got, "edges": []}
    assert vcm._codemod_campaigns(inputs) == (0, 2)
    assert vcm.situation_count("codemod-campaign", inputs) == 0

    ledger_path = tmp_path / "capabilities.json"
    vcm.capabilities.register(vcm.CODEMOD_CAMPAIGN_CAPABILITY, {"status": "wired"}, ledger_path)
    rep = vcm.report(now=now, path=ledger_path, env={}, inputs=inputs)
    row = next(r for r in rep["rows"] if r["capability"] == vcm.CODEMOD_CAMPAIGN_CAPABILITY)
    assert row["situation_count"] == 0
    assert row["first_break"] == "no_situation"
    assert row["demand_before_surface"] == 2 and row["surface_live"] == "2026-12-09"
    line = next(x for x in vcm.format_lines(rep) if "codemod-campaign:" in x)
    assert "demand 0 (+2 filed before its surface went live 2026-12-09, never offerable)" in line

    # A campaign filed after go-live is demand again, and the same issues the screen would enrol.
    fresh = [
        dict(
            _issue(repo, 900 + i, "Bump ruff to 0.9 across the fleet", now - 3600 + i),
            in_window=True,
        )
        for i, repo in enumerate(FLEET[:3])
    ]
    both = {**inputs, "fleet_issues": pre + fresh}
    assert vcm._codemod_campaigns(both) == (1, 2)
    rep2 = vcm.report(now=now, path=ledger_path, env={}, inputs=both)
    row2 = next(r for r in rep2["rows"] if r["capability"] == vcm.CODEMOD_CAMPAIGN_CAPABILITY)
    assert row2["situation_count"] == 1 and row2["first_break"] == "not_offered"
    since, before = ct.split_at_trial_start(pre + fresh)
    assert len(since) == 3 and len(before) == len(pre)


def test_fleet_issues_query_fetches_campaign_detection_fields():
    """value_chain_monitor.fleet_issues must request title, labels, and author so campaign demand
    can be detected from inputs['fleet_issues'] directly."""
    queries = []

    def gh(args):
        queries.append(args[-1])
        node = {
            "number": 42,
            "createdAt": _iso(NOW - 600),
            "state": "OPEN",
            "body": "tasks",
            "title": FLOOR,
            "labels": {"nodes": []},
            "author": {"login": "stranske", "__typename": "User"},
        }
        return (
            True,
            json.dumps(
                {
                    "data": {
                        "repository": {
                            "issues": {
                                "nodes": [node],
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                            }
                        }
                    }
                }
            ),
            "",
        )

    rows = vcm.fleet_issues(gh, NOW - vcm.WINDOW_DAYS * 86400, NOW, FLEET[:3])
    assert rows is not None and len(rows) == 3
    assert all("title" in q and "labels(" in q and "author{" in q for q in queries)
    # The stub accepts any string, so a malformed query passed here while GitHub refused every live
    # read ("Expected NAME, actual: (none)": #1656 added `author{...}` without its closing brace,
    # and the whole fleet population went unmeasured). Balance is the check a stub can make.
    for q in queries:
        body = q.split("=", 1)[1]
        assert body.count("{") == body.count("}"), body
        assert body.count("(") == body.count(")"), body
    assert vcm.situation_count("codemod-campaign", {"fleet_issues": rows}) == 1


def test_own_situation_distinguishes_unwired_detector_from_no_campaign(tmp_path, ledger):
    """An uncalled detector (0 screen runs) must report stops_at='no_screen', never 'no_campaign'."""
    db_path = tmp_path / "brain.db"
    # Tables exist (created by ledger fixture / feedback.SCHEMA), but screen() never ran.
    uncalled = lh._codemod_campaign_situation(db_path, NOW)
    assert uncalled["stops_at"] == "no_screen"
    assert uncalled["counts"]["screen runs"] == 0
    # Once screen() runs (enabled) and finds no campaign, stops_at becomes 'no_campaign'.
    _screen(ledger, [], now=NOW)
    ran_empty = lh._codemod_campaign_situation(db_path, NOW + 5)
    assert ran_empty["stops_at"] == "no_campaign"
    assert ran_empty["counts"]["screen runs"] == 1


def test_failed_and_blocked_dispatches_count_toward_max_attempts_and_stop_retrying(ledger):
    """A failing or blocked range dispatch must be recorded and counted toward MAX_DISPATCH_ATTEMPTS,
    stopping retries and releasing the lease instead of stalling 48h and retrying every round."""
    cands_err = _cands(title="Move to the new lock command", base=10)
    bad = Dispatch(error="router: no capacity")
    # Attempt 1: recorded as dispatch_failed, lease kept for one retry.
    out1 = _screen(ledger, cands_err, now=NOW, dispatch=bad)
    assert len(bad.calls) == 1
    assert out1["leases"] == 2
    assert sum(e["event"] == "dispatch_failed" for e in ct.events(ledger)) == 2
    # Attempt 2: hits MAX_DISPATCH_ATTEMPTS with 0 launches -> released immediately (fail toward motion).
    out2 = _screen(ledger, cands_err, now=NOW + 900, dispatch=bad)
    assert len(bad.calls) == 2
    assert out2["released"] == 2 and out2["leases"] == 0
    assert sum(e["event"] == "dispatch_failed" for e in ct.events(ledger)) == 4
    assert sum(e["event"] == "released" for e in ct.events(ledger)) == 2
    # Attempt 3: must NOT invoke dispatch_fn again.
    out3 = _screen(ledger, cands_err, now=NOW + 1800, dispatch=bad)
    assert len(bad.calls) == 2
    assert out3["leases"] == 0

    # Same for blocked dispatches (e.g. no eligible item / capacity rejection / BACKUP_AGENTS refusal).
    cands_blk = _cands(title="Bump the formatter pin", base=50)
    blocked_calls = []

    def blocked_dispatch(cid, targets):
        blocked_calls.append((cid, list(targets)))
        return {"launched": [], "blocked": ["no assignment"]}

    ct.screen(cands_blk, now=NOW, conn=ledger, fleet_repos=FLEET, dispatch_fn=blocked_dispatch)
    ct.screen(
        cands_blk, now=NOW + 900, conn=ledger, fleet_repos=FLEET, dispatch_fn=blocked_dispatch
    )
    ct.screen(
        cands_blk, now=NOW + 1800, conn=ledger, fleet_repos=FLEET, dispatch_fn=blocked_dispatch
    )
    assert len(blocked_calls) == ct.MAX_DISPATCH_ATTEMPTS
    assert sum(e["event"] == "dispatch_blocked" for e in ct.events(ledger)) == 4


def test_compare_and_format_read_report_never_dispatched_and_stalled_range_members(ledger):
    """compare() and format_read() must surface dispatched, never_dispatched, stalled, and released
    range members so a dispatch failure is never misread as range-lane hours to close."""
    _screen(ledger, _cands(), now=NOW, dispatch=Dispatch(error="router down"))
    _screen(ledger, _cands(), now=NOW + ct.STALL_S + 60, dispatch=Dispatch(error="router down"))

    def outcome(target, filed):
        return {
            "target": target,
            "closed": True,
            "hours_to_close": 49.0,
            "rounds": 1,
            "repairs": 0,
            "closed_unmerged": 0,
        }

    result = ct.read(conn=ledger, now=NOW + ct.STALL_S + 3600, outcome_fn=outcome)
    rng = result["campaigns"][0]["arms"]["range"]
    assert rng["dispatched"] == 0
    assert rng["never_dispatched"] == 2
    assert rng["stalled"] == 2
    assert rng["dispatch_failed"] == 2
    assert rng["dispatched_median_hours_to_close"] is None
    text = ct.format_read(result)
    assert "dispatched 0, never dispatched 2, stalled 2" in text
    assert "WARNING: no range member dispatched" in text


def test_history_prints_unmeasured_when_the_search_is_refused(monkeypatch, capsys):
    """A gh search 403 (secondary rate limit) is an unmeasured history, never a traceback."""
    import subprocess

    import campaign_trial

    def refused(_days, **_kw):
        raise subprocess.CalledProcessError(
            1,
            ["gh", "search", "issues"],
            stderr="HTTP 403: You have exceeded a secondary rate limit",
        )

    monkeypatch.setattr(campaign_trial, "search_history", refused)
    assert campaign_trial.main(["history", "--days", "30"]) == 2
    out = capsys.readouterr().out
    assert "history unmeasured" in out and "403" in out
    assert campaign_trial.main(["history", "--days", "30", "--json"]) == 2
    assert '"status": "unmeasured"' in capsys.readouterr().out

    def full(_days, **_kw):
        raise RuntimeError("search slice 2026-12-01..2026-12-03 is full")

    monkeypatch.setattr(campaign_trial, "search_history", full)
    assert campaign_trial.main(["history", "--days", "30"]) == 2
    assert "is full" in capsys.readouterr().out


# ---- usable launches (2026-12-13): the codemod-campaign and range-lane-rollout rows ------------


def _brain_with_launch_tables(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, ts INTEGER, target TEXT, "
        "task_type TEXT, agent TEXT, mode TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS run_pushes (run_id TEXT PRIMARY KEY, status TEXT, "
        "branches_json TEXT)"
    )
    conn.commit()


def test_usable_is_a_launch_whose_run_pushed_a_branch_joined_by_its_run_id(tmp_path, ledger):
    """The 2026-12-12 shape: the launch row carries the run id (`record_launch`, or a correction),
    the run pushed codex/issue-N. A launch whose run has not pushed (still working) is launched,
    not usable; one whose event names no run id is joined to the codemod run on its target."""
    _screen(ledger, _cands(n=6), dispatch=Dispatch(launch=False))
    _brain_with_launch_tables(ledger)
    cid = ct.members(ledger)[0]["campaign_id"]
    rng = sorted(m["target"] for m in ct.members(ledger) if m["arm"] == "range")
    assert len(rng) == 3
    ct.record_launch(ledger, cid, {"target": rng[0], "agent": "codex", "run_id": "run-a"})
    ct.record_launch(ledger, cid, {"target": rng[1], "agent": "codex", "run_id": "run-b"})
    ct.record_event(ledger, cid, rng[2], "dispatched", NOW, {"cid": cid, "reconciled": {}})
    ledger.execute(
        "INSERT INTO runs VALUES ('run-c', ?, ?, 'codemod', 'cursor', 'mid')", (NOW + 30, rng[2])
    )
    ledger.execute(
        "INSERT INTO run_pushes VALUES ('run-a', 'read', '[{\"branch\": \"codex/issue-1\"}]')"
    )
    ledger.execute("INSERT INTO run_pushes VALUES ('run-b', 'read', '[]')")
    ledger.execute(
        "INSERT INTO run_pushes VALUES ('run-c', 'read', '[{\"branch\": \"cursor/issue-3\"}]')"
    )
    ledger.commit()
    later = int(time.time()) + 60
    got = ct.value_chain_counts(tmp_path / "brain.db", now=later, window_s=10 * 86400 + later - NOW)
    assert got["launched"] == 3
    assert got["pushed"] == 2  # run-b pushed nothing
    assert got["launch_run_ids"] == {rng[0]: ["run-a"], rng[1]: ["run-b"], rng[2]: ["run-c"]}
    assert got["range_members"] == rng
    # Deliberate break: counting launches as usable reads 3 and fails above.


def test_a_brain_without_run_pushes_leaves_usable_unmeasured_never_zero(tmp_path, ledger):
    _screen(ledger, _cands(), dispatch=Dispatch(launch=True))
    got = ct.value_chain_counts(tmp_path / "brain.db", now=NOW + 10, window_s=86400)
    assert got["launched"] == 2 and got["pushed"] is None


def test_launch_run_ids_reads_the_launch_row_and_the_reconciled_claim():
    assert ct.launch_run_ids({"run_id": "r1", "reconciled": {"run_id": "r2"}}) == ["r1", "r2"]
    assert ct.launch_run_ids({"reconciled": {"run_id": "r2"}}) == ["r2"]
    assert ct.launch_run_ids("free text") == []
    assert ct.launch_run_ids({"run_id": 7}) == []


def _launch_edge(cap_id, run_id):
    """An accepted capability edge as `value_chain_monitor._brain` returns it, no outcome yet."""
    return {
        "capability_id": cap_id,
        "target_run_id": run_id,
        "accepted": 1,
        "counterfactual": 0,
        "target_mode": "mid",
        "target_pr_number": None,
        "target_role_name": None,
        "target_routing_metadata": None,
        "adjudicated_verdict": None,
        "verifier_verdict": None,
        "outcome_verdict": None,
        "durability": None,
        "merged": None,
        "failure_class": None,
        "outcome_recorded_ts": None,
    }


def test_the_2026_12_12_campaign_grades_both_rows_with_no_unmeasured_step(tmp_path, ledger):
    """The live shape of ct-20261212-2f6ab962: 13 members (6 range), one range member launched
    (Counter_Risk#1313, run pushed codex/issue-1313, PR merged, no outcome ingested yet), and a
    codemod-campaign edge on a second run whose spawn failed (Deliverable-Render#208, never
    launched). Before 2026-12-13 codemod-campaign read `usable unmeasured` and range-lane-rollout
    `demand unmeasured; invocation 0`; both first breaks read `unmeasured`."""
    _screen(ledger, _cands(n=6), dispatch=Dispatch(launch=False))
    _brain_with_launch_tables(ledger)
    cid = ct.members(ledger)[0]["campaign_id"]
    rng = sorted(m["target"] for m in ct.members(ledger) if m["arm"] == "range")
    ct.record_launch(ledger, cid, {"target": rng[0], "agent": "codex", "run_id": "run-cr"})
    # A second launch still working: launched, not yet usable.
    ct.record_launch(ledger, cid, {"target": rng[1], "agent": "cursor", "run_id": "run-wip"})
    ledger.execute("INSERT INTO run_pushes VALUES ('run-cr', 'read', '[{\"branch\": \"b\"}]')")
    ledger.commit()
    now = int(time.time()) + 60
    window = vcm.WINDOW_DAYS * 86400
    trial = ct.value_chain_counts(tmp_path / "brain.db", now=now, window_s=window)
    edges = [
        _launch_edge(vcm.CODEMOD_CAMPAIGN_CAPABILITY, "run-cr"),
        _launch_edge(vcm.CODEMOD_CAMPAIGN_CAPABILITY, "run-never-spawned"),
    ]
    opener = ["stranske/Ready#1", "stranske/Pension-Data#2", rng[0]]  # one target in both: once
    population = vcm._range_lane_population(tmp_path / "brain.db", now, trial, opener, edges)
    assert population["demand"] == 2 + 3
    assert population["invocation_count"] == 2 and population["usable"] == 1
    assert population["launch_run_ids"] == ["run-cr", "run-wip"]
    # The lane takes the campaign's edge only on the run it launched.
    lane_edges = vcm.range_lane_edges(edges, population["launch_run_ids"])
    assert [e["target_run_id"] for e in lane_edges] == ["run-cr"]

    ledger_path = tmp_path / "capabilities.json"
    for cap in (vcm.CODEMOD_CAMPAIGN_CAPABILITY, vcm.RANGE_LANE_CAPABILITY):
        vcm.capabilities.register(cap, {"status": "wired"}, ledger_path)
    campaign = [
        dict(
            _issue(repo, 500 + i, "Move pinned models to current catalog versions", now - 7200 + i),
            in_window=True,
        )
        for i, repo in enumerate(FLEET[:6])
    ]
    inputs = {
        "fleet_issues": campaign,
        "campaign_trial": {**trial, "screen_runs": 3},
        "edges": edges,
        "populations": {vcm.RANGE_LANE_CAPABILITY: population},
    }
    rep = vcm.report(now=now, path=ledger_path, env={}, inputs=inputs)
    rows = {r["capability"]: r for r in rep["rows"]}
    cm, rl = rows[vcm.CODEMOD_CAMPAIGN_CAPABILITY], rows[vcm.RANGE_LANE_CAPABILITY]
    assert cm["invocation_count"] == 1  # one campaign dispatched
    assert cm["usable"] == 1 and "usable_reason" not in cm  # deliberate break: launched reads 2
    assert cm["first_break"] == "no_outcome"  # the merged PR's outcome is not ingested yet
    steps = (rl["situation_count"], rl["invocation_count"], rl["usable"], rl["acted_on"])
    assert steps == (5, 2, 1, 1)
    assert rl["first_break"] == "no_outcome"
    for line in vcm.format_lines(rep):
        if line.strip().startswith(("codemod-campaign:", "range-lane-rollout:")):
            assert "unmeasured" not in line, line


def test_an_unread_opener_population_or_brain_leaves_the_range_row_unmeasured(tmp_path):
    trial = {"range_members": ["a#1"], "launch_run_ids": {}}
    assert vcm._range_lane_population(tmp_path / "x.db", NOW, trial, None, [])["demand"] is None
    got = vcm._range_lane_population(tmp_path / "x.db", NOW, None, ["b#2"], [])
    assert got["demand"] is None and got["invocation_count"] is None and got["usable"] is None
    got = vcm._range_lane_population(tmp_path / "x.db", NOW, trial, ["b#2"], None)
    assert got["demand"] == 2 and got["invocation_count"] is None
    # Zero launches is a measured zero (nothing to join), not an unread Brain.
    got = vcm._range_lane_population(tmp_path / "x.db", NOW, trial, [], [])
    assert (got["demand"], got["invocation_count"], got["usable"]) == (1, 0, 0)


def test_a_range_lane_launch_recorded_with_its_tier_mode_reaches_the_local_outcome_ingest(
    tmp_path, monkeypatch
):
    """2026-12-12: the range lane's Counter_Risk#1313 run was recorded `mode='mid'` (the router's
    tier: `dispatcher.run` records it when an assignment carries no `feedback_mode`). The local
    ingest selected only 'local' and composer/full/cheap, so the run's merged PR never became an
    outcome and both campaign rows read `outcome 0 (+1 open)` indefinitely."""
    import outcomes

    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "f.db")
    feedback.record_run(
        "stranske__Counter_Risk_1313-codex-1",
        "stranske/Counter_Risk#1313",
        "codemod",
        "codex",
        mode="mid",
    )
    pending = [r["run_id"] for r in outcomes._pending_runs("local")]
    assert pending == ["stranske__Counter_Risk_1313-codex-1"]  # break: drop "mid" -> []
    assert outcomes.is_local_delegate("mid", "stranske/Counter_Risk#1313") is True


def test_a_run_carrying_the_range_lane_gets_its_acted_on_edge(tmp_path, monkeypatch):
    """Without an edge the range-lane-rollout row can never read acted_on (2026-12-13)."""
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "f.db")
    monkeypatch.setattr(
        feedback, "_resolve_capability_versions", lambda ids: [f"v:{i}" for i in ids]
    )
    feedback.record_run(
        "run-r",
        "o/r#1",
        "codemod",
        "codex",
        mode="local",
        capability_ids=["codemod-campaign", "range-lane-rollout"],
    )
    with feedback._conn() as c:
        got = sorted(
            r[0]
            for r in c.execute(
                "SELECT capability_id FROM influence_edges WHERE target_run_id='run-r'"
            )
        )
    assert got == ["codemod-campaign", "range-lane-rollout"]


# ---- 2026-12-13: a target that does not launch gives back the router's claim -------------------


def _router_plan(agent, *, raise_after_claims=None):
    """build_rollout as the router runs it: each target claimed for `agent` with THIS process's pid
    (router.py `claims.claim(tgt, entry["agent"])`), then the decision, or the raise that followed.
    """

    def plan(**kw):
        items = kw["backlog_payload"]["items"]
        for item in items:
            assert claims.claim(item["target"], agent)
        if raise_after_claims is not None:
            raise raise_after_claims
        return {
            "eligible": True,
            "decision": {"assignments": [{"target": i["target"], "agent": agent} for i in items]},
        }

    return plan


def _dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def test_a_plan_that_raises_after_claiming_leaves_every_target_leased_to_the_trial(ledger):
    """The 2026-12-12 sequence: the router claimed the range half, then raised recording a decision
    (21:46:37). Its claims outlived the dispatch child, so the trial could not re-lease, and the
    opener started Deliverable-Render#208 and Fine-Art-Archive#946 within three minutes. Now the
    child gives the claims back, and every range target reads as the trial's own lease."""
    plan = _router_plan("cursor", raise_after_claims=OverflowError("Python int too large"))
    out = ct.screen(
        _cands(n=13),
        now=NOW,
        conn=ledger,
        fleet_repos=FLEET,
        dispatch_fn=_child(ledger, lambda d: {}, plan=plan),
    )
    rng = sorted(m["target"] for m in ct.members(ledger) if m["arm"] == "range")
    assert len(rng) == 6
    assert [(claims.holder(t) or {}).get("agent") for t in rng] == [ct.TRIAL_AGENT] * 6
    assert out["lease_lost"] == 0
    assert "lease lost 0" in ct.format_screen(out)


def test_only_targets_that_did_not_launch_give_their_claim_back(ledger):
    """Launched: the dispatcher restamped the claim with its child, so it stays. Skipped, or raised
    before a child was stamped: given back. Raised after a child was stamped (did it launch?
    unknown): kept."""
    _screen(ledger, _cands(n=13))
    rows = ct.members(ledger)
    cid = rows[0]["campaign_id"]
    rng = sorted(m["target"] for m in rows if m["arm"] == "range")
    launched, skipped, raised, unknown = rng[:4]
    running = os.getppid()  # a live process that is not this one: the launched child

    def run(decision):
        target = decision["assignments"][0]["target"]
        if target in (launched, unknown):
            assert claims.update_metadata(target, "codex", pid=running)
        if target == raised:
            raise RuntimeError("process start failed")
        if target == unknown:
            raise RuntimeError("raised after the child was stamped")
        if target == launched:
            return {"launched": [{"target": target, "agent": "codex"}]}
        return {"launched": [], "skipped": [{"assignment": {}, "reason": "provision failed"}]}

    got = ct.dispatch_range(
        cid,
        rng[:4],
        conn=ledger,
        gh=lambda args: {"state": "OPEN", "title": "t", "body": BODY, "labels": []},
        plan_fn=_router_plan("codex"),
        run_fn=run,
        release_fn=lambda t: claims.release(t, ct.TRIAL_AGENT),
    )

    assert [r["target"] for r in got["launched"]] == [launched]
    assert sorted(got["released_claims"]) == sorted([skipped, raised])
    assert claims.holder(launched)["agent"] == "codex"
    assert claims.holder(unknown)["agent"] == "codex"
    for target in (skipped, raised):
        assert not (claims._claims_dir() / claims._slug(target)).exists()


def test_release_unlaunched_frees_only_a_claim_this_process_alone_stamped(ledger):
    ours, other = os.getpid(), os.getppid()
    assert claims.claim("o/r#1", "codex") and claims.release_unlaunched("o/r#1") is True
    assert claims.holder("o/r#1") is None
    assert claims.claim("o/r#2", "codex", pid=other) and claims.release_unlaunched("o/r#2") is False
    assert claims.claim("o/r#3", ct.TRIAL_AGENT, pid=0)  # the trial's lease names no process
    assert claims.release_unlaunched("o/r#3") is False
    assert claims.claim("o/r#4", "codex") and claims.update_metadata("o/r#4", "codex", pids=[other])
    assert claims.release_unlaunched("o/r#4") is False  # ours and a launched child: launched
    assert claims.claim("o/r#5", "codex")
    (claims._claims_dir() / claims._slug("o/r#5") / "meta").write_text("{not json")
    assert claims.release_unlaunched("o/r#5") is False  # unreadable is unknown, not "unlaunched"
    assert claims.release_unlaunched("o/r#6") is False  # no claim at all
    assert claims.claim("o/r#7", "codex", pid=other)
    assert claims.release_unlaunched("o/r#7", pid=other) is True
    assert ours != other


def test_failed_removal_preserves_the_dispatch_report(ledger, monkeypatch):
    _screen(ledger, _cands())
    row = next(m for m in ct.members(ledger) if m["arm"] == "range")
    target = row["target"]
    claim_dir = claims._claims_dir() / claims._slug(target)
    skipped = {"target": target, "reason": "provision failed"}

    def run(_decision):
        def refuse_removal(path, *, ignore_errors=False):
            assert path == claim_dir
            if not ignore_errors:
                raise PermissionError("claim directory removal refused")

        monkeypatch.setattr(claims.shutil, "rmtree", refuse_removal)
        return {"skipped": [skipped]}

    got = ct.dispatch_range(
        row["campaign_id"],
        [target],
        conn=ledger,
        gh=lambda args: {"state": "OPEN", "title": "t", "body": BODY, "labels": []},
        plan_fn=_router_plan("codex"),
        run_fn=run,
        release_fn=lambda t: claims.release(t, ct.TRIAL_AGENT),
    )

    assert claim_dir.is_dir()
    assert got["launched"] == got["failed"] == got["released_claims"] == []
    assert got["skipped"] == [skipped]


@pytest.mark.parametrize("stamp_failure", ["false", "exception", "start failure", "report", None])
def test_dispatch_claim_survives_an_unstamped_worker(
    ledger, monkeypatch, tmp_path, request, stamp_failure
):
    import dispatcher

    _screen(ledger, _cands())
    row = next(m for m in ct.members(ledger) if m["arm"] == "range")
    target = row["target"]
    worker = None
    monkeypatch.setattr(dispatcher, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(dispatcher.feedback, "record_run", lambda *_a, **_kw: None)
    monkeypatch.setattr(dispatcher.adapters, "record_ledger", lambda *_a, **_kw: None)
    monkeypatch.setattr(dispatcher.adapters, "wrapper_python", lambda: sys.executable)
    monkeypatch.setattr(dispatcher.adapters, "done_marker_cmd", lambda *_a, **_kw: "true")
    monkeypatch.setattr(dispatcher, "write_heartbeat", lambda: None)
    real_update = claims.update_metadata
    real_popen = subprocess.Popen

    def popen(_argv, **kwargs):
        nonlocal worker
        if stamp_failure == "start failure":
            raise OSError("process creation refused")
        # Use a real detached Bash worker without invoking any agent or release command. `bash -c`,
        # not the dispatcher's `-lc`: a login shell reads the machine's profile, which is not in
        # the repository and took over 5 s under load (2026-12-13).
        kwargs["stdin"] = subprocess.PIPE
        worker = real_popen(["bash", "-c", "read -r line"], **kwargs)
        request.addfinalizer(lambda: worker.communicate(timeout=30))
        return worker

    def update_metadata(*args, **kwargs):
        if worker is not None and kwargs.get("pid") == worker.pid:
            if stamp_failure in ("false", "report"):
                return False
            if stamp_failure == "exception":
                raise OSError("PID stamp refused")
        return real_update(*args, **kwargs)

    monkeypatch.setattr(dispatcher.subprocess, "Popen", popen)
    monkeypatch.setattr(claims, "update_metadata", update_metadata)
    monkeypatch.setattr(
        dispatcher,
        "plan_dispatch",
        lambda assignment, **_kw: {
            **assignment,
            "mode": "medium",
            "task_type": "codemod",
            "cwd": str(tmp_path),
            "wrapped": "true",
            "run_id": "test-worker",
        },
    )

    def dispatch():
        return ct.dispatch_range(
            row["campaign_id"],
            [target],
            conn=ledger,
            gh=lambda args: {"state": "OPEN", "title": "t", "body": BODY, "labels": []},
            plan_fn=_router_plan("codex"),
            run_fn=dispatcher.run,
            release_fn=lambda t: claims.release(t, ct.TRIAL_AGENT),
        )

    if stamp_failure == "report":

        def fail_report(*_args):
            raise OSError("launch report refused")

        monkeypatch.setattr(ct, "record_launch", fail_report)
        with pytest.raises(OSError, match="launch report refused"):
            dispatch()
    else:
        got = dispatch()
        if stamp_failure == "start failure":
            assert got["released_claims"] == [target]
            assert got["launched"] == []
            assert got["failed"] == [
                {"target": target, "error": "OSError: process creation refused"}
            ]
            return
        assert got["released_claims"] == []
        assert [hit["target"] for hit in got["launched"]] == [target]

    assert worker is not None and worker.poll() is None
    assert not claims.release_unlaunched(target)
    router_pid = os.getpid()
    real_pid_alive = claims._pid_alive
    monkeypatch.setattr(claims, "_pid_alive", lambda pid: pid != router_pid and real_pid_alive(pid))
    assert claims.holder(target)["agent"] == "codex"
    assert not claims.claim(target, "codex")
    worker.communicate(timeout=30)
    assert claims.holder(target) is None


def _age_claim(target, seconds):
    """Make a claim look `seconds` old to the TTL and to `reap_stale`'s dead-pid grace."""
    path = claims._claims_dir() / claims._slug(target)
    meta = claims._read_meta(path)
    meta["ts"] = time.time() - seconds
    claims._write_meta(path, meta)
    os.utime(path / "meta", (time.time() - seconds, time.time() - seconds))


def test_a_stamped_launch_drains_after_its_wrapper_dies_though_a_descendant_lives(
    ledger, tmp_path, request
):
    """2026-12-13, reproduced: the worker's detached descendant inherits the launch guard. With the
    guard outliving the pid stamp, a killed wrapper (no release of its own) left the claim held for
    the descendant's lifetime: `holder` said codex, `reap_stale` reaped nothing past TTL and grace,
    and no agent could claim the target. Once the pid is stamped, the guard is gone."""
    target = "o/r#1"
    pidfile = tmp_path / "descendant.pid"
    detach = (
        f"import os, time; os.setsid(); open({str(pidfile)!r}, 'w').write(str(os.getpid())); "
        "time.sleep(60)"
    )

    def cleanup():
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
            except (ProcessLookupError, ValueError):
                pass

    request.addfinalizer(cleanup)
    assert claims.claim(target, "codex")
    with claims.launch_guard(target, "codex") as fds:
        assert fds  # the guard was taken for our own claim
        wrapper = subprocess.Popen(
            ["bash", "-c", f"{sys.executable} -c {shlex.quote(detach)} & sleep 60"],
            start_new_session=True,
            pass_fds=fds,
        )
    assert claims.update_metadata(target, "codex", pid=wrapper.pid)
    deadline = time.time() + 10
    while not pidfile.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert pidfile.exists()
    assert claims.holder(target)["agent"] == "codex"  # held while the wrapper runs

    os.killpg(wrapper.pid, signal.SIGKILL)  # the run's group; the setsid'd descendant survives
    wrapper.wait()
    os.kill(int(pidfile.read_text()), 0)  # still alive, still holding its inherited descriptor
    _age_claim(target, claims.REAP_GRACE_SECONDS + 60)
    assert claims.holder(target) is None
    assert claims.reap_stale() == [target]
    assert claims.claim(target, "cursor")


def test_readers_probing_the_launch_guard_never_block_each_other_or_a_launch(ledger):
    """A reader's probe holds the guard for microseconds. Two readers must not read a free claim as
    held, and a launch that meets a probe waits it out instead of failing the dispatch."""
    target = "o/r#2"
    assert claims.claim(target, "codex")
    path = claims._claims_dir() / claims._slug(target)
    (path / ".launch").touch()
    with (path / ".launch").open("rb") as reader:
        fcntl.flock(reader, fcntl.LOCK_SH | fcntl.LOCK_NB)  # another reader, mid-probe
        assert claims._launch_in_progress(path) is False

        def probe_ends():
            time.sleep(0.2)
            fcntl.flock(reader, fcntl.LOCK_UN)

        ender = threading.Thread(target=probe_ends)
        ender.start()
        try:
            with claims.launch_guard(target, "codex") as fds:
                assert fds  # waited out the probe and took the guard
                assert claims._launch_in_progress(path) is True
        finally:
            ender.join()


def test_a_guard_still_busy_after_the_wait_launches_without_one_and_says_so(
    ledger, monkeypatch, capsys
):
    target = "o/r#3"
    assert claims.claim(target, "codex")
    path = claims._claims_dir() / claims._slug(target)
    (path / ".launch").touch()
    monkeypatch.setattr(claims, "LAUNCH_GUARD_WAIT_SECONDS", 0.1)
    with (path / ".launch").open("rb") as stuck:
        fcntl.flock(stuck, fcntl.LOCK_SH | fcntl.LOCK_NB)
        with claims.launch_guard(target, "codex") as fds:
            assert fds == ()
    assert "launching o/r#3 for codex without a launch guard" in capsys.readouterr().err

    def no_locks(*_a):
        raise OSError(45, "Operation not supported")  # EOPNOTSUPP: no flock on this filesystem

    monkeypatch.setattr(claims.fcntl, "flock", no_locks)
    with claims.launch_guard(target, "codex") as fds:
        assert fds == ()  # a filesystem without locks never aborts the launch
    assert "Operation not supported" in capsys.readouterr().err


def test_a_lease_the_trial_cannot_take_is_counted(ledger):
    """A claim dir another agent left with a dead pid reads as free to the opener, and the trial
    cannot take it (`claim` never takes over). The screen says so instead of staying silent."""
    _screen(ledger, _cands())
    target = next(m["target"] for m in ct.members(ledger) if m["arm"] == "range")
    claims.release(target, ct.TRIAL_AGENT)
    assert claims.claim(target, "cursor", pid=_dead_pid())
    assert claims.holder(target) is None  # free to the opener
    out = _screen(ledger, _cands(), now=NOW + 900)
    assert out["lease_lost"] == 1
    assert "lease lost 1" in ct.format_screen(out)


def test_a_pre_popen_influence_edge_does_not_count_as_a_confirmed_launch(tmp_path, monkeypatch):
    """`feedback.record_run` runs before `subprocess.Popen` in `dispatcher._spawn`; a failed spawn
    can leave a range-lane influence edge with no live process."""
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "f.db")
    monkeypatch.setattr(
        feedback, "_resolve_capability_versions", lambda ids: [f"v:{i}" for i in ids]
    )
    feedback.record_run(
        "run-failed-spawn",
        "stranske/Deliverable-Render#208",
        "codemod",
        "codex",
        mode="mid",
        capability_ids=["codemod-campaign", "range-lane-rollout"],
    )
    trial = {
        "range_members": ["stranske/Counter_Risk#1313"],
        "launch_run_ids": {"stranske/Counter_Risk#1313": ["run-ok"]},
    }
    edges = [
        _launch_edge(vcm.RANGE_LANE_CAPABILITY, "run-failed-spawn"),
        _launch_edge(vcm.CODEMOD_CAMPAIGN_CAPABILITY, "run-ok"),
    ]
    pop = vcm._range_lane_population(tmp_path / "f.db", NOW, trial, [], edges)
    assert pop["invocation_count"] == 1 and pop["launch_run_ids"] == ["run-ok"]
    # Deliberate break: counting every influence edge reads 2.


def test_a_daily_slot_edge_counts_after_post_spawn_brain_evidence(tmp_path, monkeypatch):
    """Daily-slot launches not named in the trial record still count once post-spawn tables say
    the run started."""
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "f.db")
    monkeypatch.setattr(
        feedback, "_resolve_capability_versions", lambda ids: [f"v:{i}" for i in ids]
    )
    feedback.record_run(
        "run-daily",
        "o/r#9",
        "codemod",
        "codex",
        mode="local",
        capability_ids=["range-lane-rollout"],
    )
    with feedback._conn() as con:
        con.execute(
            "INSERT INTO costs (run_id, tokens_in, tokens_out, cost_usd, latency_s, source, "
            "pulled_ts) VALUES ('run-daily', 0, 0, 0.0, 0.0, 'test', ?)",
            (NOW,),
        )
    trial = {"range_members": [], "launch_run_ids": {}}
    edges = [_launch_edge(vcm.RANGE_LANE_CAPABILITY, "run-daily")]
    pop = vcm._range_lane_population(tmp_path / "f.db", NOW, trial, [], edges)
    assert pop["invocation_count"] == 1 and pop["launch_run_ids"] == ["run-daily"]


def test_process_creation_failure_after_record_run_is_not_a_confirmed_launch(tmp_path, monkeypatch):
    """End-to-end: `dispatcher._spawn` records the run and its `range-lane-rollout` edge, then
    Popen fails; the monitor reads the persisted Brain edges and must not credit that run as a
    confirmed range-lane launch."""
    import dispatcher as d

    brain = tmp_path / "f.db"
    monkeypatch.setattr(feedback, "DB_PATH", brain)
    monkeypatch.setattr(d.feedback, "DB_PATH", brain)
    monkeypatch.setattr(
        feedback, "_resolve_capability_versions", lambda ids: [f"v:{i}" for i in ids]
    )
    monkeypatch.setattr(d, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(d, "ORCH_DIR", tmp_path)
    monkeypatch.setattr(d, "CLAIMS_PY", tmp_path / "claims.py")
    monkeypatch.setattr(d.claims, "update_metadata", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        d.adapters,
        "record_ledger",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(d.adapters, "wrapper_python", lambda: "/usr/bin/python3")
    monkeypatch.setattr(d.adapters, "done_marker_cmd", lambda *_a, **_kw: "true")

    def refuse_popen(*_args, **_kwargs):
        raise OSError("synthetic process refusal")

    monkeypatch.setattr(d.subprocess, "Popen", refuse_popen)

    plan = {
        "agent": "codex",
        "target": "o/r#9",
        "mode": "medium",
        "task_type": "codemod",
        "cwd": str(tmp_path),
        "wrapped": "true",
        "run_id": "run-popen-failed",
        "capability_ids": ["range-lane-rollout"],
    }
    with pytest.raises(OSError, match="synthetic process refusal"):
        d._spawn(plan)

    now = int(time.time()) + 60
    edges = vcm._brain(brain, now - vcm.WINDOW_DAYS * 86400, now)["edges"]
    own = vcm.own_edges_of(edges, vcm.RANGE_LANE_CAPABILITY)
    assert own is not None and [e["target_run_id"] for e in own] == ["run-popen-failed"]

    trial = {"range_members": [], "launch_run_ids": {}}
    pop = vcm._range_lane_population(brain, now, trial, [], edges)
    assert pop["invocation_count"] == 0 and pop["launch_run_ids"] == []
    assert vcm.range_lane_edges(edges, pop["launch_run_ids"]) == []


def test_pre_spawn_attempts_and_unspawned_outcomes_do_not_confirm_a_launch(tmp_path, monkeypatch):
    """Pre-spawn `execution_attempts(status='started')`, failed-spawn attempts, and GitHub-inferred
    `outcomes` rows alone cannot confirm a launch; post-spawn completion/attempt evidence does,
    and an unreadable Brain leaves edge confirmation unmeasured rather than zero."""
    brain = tmp_path / "f.db"
    monkeypatch.setattr(feedback, "DB_PATH", brain)
    monkeypatch.setattr(
        feedback, "_resolve_capability_versions", lambda ids: [f"v:{i}" for i in ids]
    )
    for rid in ("run-pre-spawn", "run-start-failed", "run-completed"):
        feedback.record_run(
            rid,
            "o/r#11",
            "codemod",
            "codex",
            mode="mid",
            capability_ids=["range-lane-rollout"],
        )
    feedback.record_execution_attempt(
        "run-pre-spawn",
        attempt_id="attempt:profile:run-pre-spawn",
        operation_role="worker",
        profile_id="p-1",
        status="started",
    )
    feedback.record_outcome(
        "run-pre-spawn",
        durability="abandoned",
        failure_class=feedback.UNATTRIBUTED_CLOSING_PR,
    )
    feedback.record_execution_attempt(
        "run-start-failed",
        attempt_id="attempt:profile:run-start-failed",
        operation_role="worker",
        profile_id="p-1",
        status="failed",
        fallback_reason="profile_process_start_failed",
    )
    feedback.record_completion_event(
        "run-completed",
        event_type="completion",
        phase="execution",
        producer="ledger_reconcile",
        status="succeeded",
        payload={"workflow_ids": ["local-execution-ledger"], "result": {"status": "complete"}},
    )

    now = int(time.time()) + 60
    edges = vcm._brain(brain, now - vcm.WINDOW_DAYS * 86400, now)["edges"]
    trial = {"range_members": [], "launch_run_ids": {}}
    pop = vcm._range_lane_population(brain, now, trial, [], edges)
    assert pop["invocation_count"] == 1 and pop["launch_run_ids"] == ["run-completed"]
    assert [e["target_run_id"] for e in vcm.range_lane_edges(edges, pop["launch_run_ids"])] == [
        "run-completed"
    ]

    unread = vcm._range_lane_population(tmp_path / "missing.db", now, trial, [], edges)
    assert (
        unread["invocation_count"] is None
        and unread["launch_run_ids"] is None
        and unread["usable"] is None
    )
    assert vcm.range_lane_edges(edges, unread["launch_run_ids"]) is None
