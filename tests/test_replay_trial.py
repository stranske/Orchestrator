"""replay_trial: the paired-replay harness. No live agents or GitHub reads."""

import hashlib
import json
import os
import runpy
import shlex
import subprocess
import sys

import pytest

import replay_trial as rt

# Taken before the no-spawn guard replaces it, for tests with local-only subprocess fixtures.
_REAL_RUN, _REAL_POPEN, _REAL_RATE_CORE = subprocess.run, subprocess.Popen, rt._rate_core


@pytest.fixture(autouse=True)
def _no_spawn(monkeypatch, tmp_path):
    def refuse(*a, **k):
        raise AssertionError("a replay_trial test tried to start a process")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    # The GitHub budget read is a process of its own, and the test-file cache writes under DATA: neither
    # may reach a test's faked answers or the live trial state.
    monkeypatch.setattr(rt, "_rate_core", lambda: None)  # unknown budget: await_api_budget goes on
    monkeypatch.setattr(rt, "spend_api_call", lambda *a, **k: 1)  # the call ledger lives under DATA
    cache = tmp_path / "blob-cache"
    monkeypatch.setattr(
        rt, "blob_cache", lambda repo, merge, path: cache / rt.slug(repo) / merge / path
    )


def row(key, agent, caps, ok, changed=True):
    return {
        "key": key,
        "agent": agent,
        "arm": rt.arm_name(caps),
        "caps": sorted(caps),
        "pass": ok,
        "changed": changed,
    }


def issue(n, body="body"):
    return {"repo": "o/r", "issue": n, "title": f"t{n}", "body": body}


def test_arm_names_are_order_free_and_name_the_empty_arm():
    assert rt.arm_name(["b", "a", "a"]) == "a+b"
    assert rt.arm_name([]) == "none"


def test_k_candidates_share_one_baseline_and_all_is_optional():
    arms = rt.trial_arms(["base"], ["x", "y", "base"], include_all=False)
    assert arms == [("base",), ("base", "x"), ("base", "y")]
    assert rt.trial_arms(["base"], ["x", "y"], include_all=True)[-1] == ("base", "x", "y")
    assert rt.trial_arms([], ["x"], include_all=True) == [(), ("x",)]  # one candidate: no `all` arm


def test_legacy_pairs_spread_into_one_row_per_arm():
    legacy = [
        {
            "key": "o/r#1",
            "agent": "cursor",
            "detail": {"A": {"pass": False, "changed": True}, "B": {"pass": True, "changed": True}},
        }
    ]
    rows = rt.legacy_arm_rows(legacy)
    assert {(r["arm"], r["pass"]) for r in rows} == {("none", False), ("runtime-ac-checks", True)}


def test_compare_counts_discordant_pairs_and_drops_arms_that_changed_nothing():
    rows = [
        row("o/r#1", "cursor", [], False),
        row("o/r#1", "cursor", ["x"], True),  # better
        row("o/r#2", "vibe", [], True),
        row("o/r#2", "vibe", ["x"], False),  # worse
        row("o/r#3", "vibe", [], True),
        row("o/r#3", "vibe", ["x"], True),  # concordant
        row("o/r#4", "vibe", [], False),
        row("o/r#4", "vibe", ["x"], True, changed=False),  # infra
        row("o/r#5", "vibe", ["x"], True),  # unpaired
    ]
    out = rt.compare(rows, (), ("x",))
    assert (out["pairs"], out["better"], out["worse"], out["infra"]) == (3, 1, 1, 1)
    assert out["agents"] == {"cursor": [1, 0, 1], "vibe": [2, 2, 1]}


def test_a_retried_arm_counts_its_run_that_changed_something():
    rows = [
        row("o/r#1", "cursor", [], False),
        row("o/r#1", "cursor", ["x"], False, changed=False),
        row("o/r#1", "cursor", ["x"], True),
    ]
    assert rt.compare(rows, (), ("x",))["better"] == 1


def test_sign_test_and_holm():
    assert rt.sign_p(18, 21) == pytest.approx(0.000745, abs=1e-6)
    assert rt.sign_p(0, 0) is None
    adj = rt.holm(
        {"a": 0.01, "b": 0.04, "c": None}
    )  # c has no discordant pair: still in the family
    assert adj == {"a": pytest.approx(0.03), "b": pytest.approx(0.08), "c": None}


def test_plan_keeps_each_issues_agent_skips_inapplicable_arms_and_retries_once():
    arms = [("base",), ("base", "x"), ("base", "y")]
    usable = [(0, issue(1)), (1, issue(2)), (2, issue(3))]
    rows = [
        row("o/r#1", "muse", ["base"], True),  # agent fixed by history
        row("o/r#2", "cursor", ["base"], True, changed=False),
    ]  # one failed attempt

    def no_y_on_3(c, a):
        return not (c["issue"] == 3 and "y" in a)

    todo = rt.plan(usable, rows, arms, ["cursor", "vibe", "muse"], applicable=no_y_on_3)
    got = {(i, agent, rt.arm_name(a)) for i, agent, a in todo}
    assert (0, "muse", "base+x") in got and (0, "muse", "base") not in got
    assert (1, "cursor", "base") in got  # retried
    assert all(not (i == 2 and "y" in name) for i, _, name in got)
    # an issue whose agent is not offered now waits
    assert not [t for t in rt.plan(usable[:1], rows, arms, ["cursor"]) if t[0] == 0]
    # two failed attempts: no third
    rows2 = rows + [row("o/r#2", "cursor", ["base"], True, changed=False)]
    assert (1, "cursor", "base") not in {
        (i, a, rt.arm_name(x)) for i, a, x in rt.plan(usable[1:2], rows2, arms, ["cursor"])
    }


def test_an_issue_whose_absent_agent_left_nothing_that_counts_is_reassigned():
    # muse ran both arms and changed nothing (a quota outage): with muse not offered, the issue is
    # handed to an offered agent for both arms instead of waiting for muse forever.
    arms = [("base",), ("base", "x")]
    dead = [row("o/r#1", "muse", list(a), False, changed=False) for a in arms]
    todo = {
        (i, ag, rt.arm_name(a)) for i, ag, a in rt.plan([(0, issue(1))], dead, arms, ["cursor"])
    }
    assert todo == {(0, "cursor", "base"), (0, "cursor", "base+x")}
    # one counted muse arm: the issue keeps muse, so that arm keeps its partner
    live = [row("o/r#1", "muse", ["base"], True)] + dead[1:]
    assert not rt.plan([(0, issue(1))], live, arms, ["cursor"])


def test_an_issue_where_only_the_baseline_applies_is_not_planned():
    todo = rt.plan(
        [(0, issue(1))],
        [],
        [("base",), ("base", "x")],
        ["cursor"],
        applicable=lambda c, a: a == ("base",),
    )
    assert todo == []


def test_plan_baseline_only_schedules_sixty_runs_with_one_arm():
    """``--baseline-only`` needs one applicable arm per situation, not two (#1752).

    Verified on parent ``baa39294^`` (main at ``1ec32a2a``): keep this test file and check out
    pre-fix ``src/replay_trial.py``; ``plan()`` has no ``baseline_only`` argument (TypeError) and
    ``run --baseline-only`` prints ``runs to do: 0`` for 60 usable situations with no stored rows.
    """
    usable = [(i, issue(i)) for i in range(60)]
    arms = [("base",)]
    todo = rt.plan(usable, [], arms, ["cursor"], baseline_only=True)
    assert len(todo) == 60
    assert {i for i, _, _ in todo} == set(range(60))
    assert all(agent == "cursor" and arm == ("base",) for _, agent, arm in todo)


def test_brief_is_none_when_any_capability_has_nothing_to_add():
    prep = {"x": lambda ctx: "X-BLOCK", "none": lambda ctx: None}
    text = rt.brief(issue(1), ["x"], prep=prep, implement=lambda s: s)
    assert text.endswith("X-BLOCK") and rt.ENV_NOTE in text
    assert rt.brief(issue(1), ["x", "none"], prep=prep, implement=lambda s: s) is None
    assert rt.brief(issue(1), ["unknown"], prep=prep, implement=lambda s: s) is None


def test_report_names_both_arms_and_the_holm_value():
    rows = [row(f"o/r#{n}", "cursor", ["b"], False) for n in range(6)]
    rows += [row(f"o/r#{n}", "cursor", ["b", "x"], True) for n in range(6)]
    lines = rt.report(rows, ["b"], ["x"])
    assert lines[0].startswith("replay trial b+x vs b: pairs 6")
    assert "better 6, worse 0" in lines[0] and "Holm 0.0156" in lines[0]


def test_a_pytest_internal_error_is_a_scorer_failure_not_evidence():
    assert rt.scorer_error({"cmd": {"rc": 3}}) and not rt.scorer_error({"cmd": {"rc": 1}})
    rows = [row("o/r#1", "cursor", [], False), row("o/r#1", "cursor", ["x"], True)]
    rows[0]["scorer_error"] = True
    out = rt.compare(rows, (), ("x",))
    assert (out["pairs"], out["infra"]) == (0, 1)
    # and it is retried
    todo = rt.plan([(0, issue(1))], rows, [(), ("x",)], ["cursor"])
    assert [(i, a, rt.arm_name(x)) for i, a, x in todo] == [(0, "cursor", "none")]


def test_a_control_counts_only_under_the_environment_it_was_measured_in(monkeypatch):
    monkeypatch.setattr(rt, "venv_id", lambda v: "2000000000000000000")
    cands = [issue(1), issue(2), issue(3)]
    nodes = {"base_nodes": {"c": 1}}  # recorded the base's exit codes: judgeable by today's rule
    controls = [
        {"key": "o/r#1", "venv": "2000000000000000000", "ts": 3e9, "usable": True, **nodes},
        {"key": "o/r#2", "venv": "1000000000000000000", "usable": True, **nodes},  # another build
        {"key": "o/r#3", "ts": 1.0, "usable": True, **nodes},  # measured before this build
    ]
    assert set(rt.current_controls(controls, cands)) == {"o/r#1"}
    controls.append({"key": "o/r#3", "ts": 3e9, "usable": True, **nodes})  # re-measured after it
    assert set(rt.current_controls(controls, cands)) == {"o/r#1", "o/r#3"}


def test_an_older_usable_control_without_base_exit_codes_is_measured_again(monkeypatch):
    # It stored only pass/fail, so a timeout at base would look like a clean rejection.
    monkeypatch.setattr(rt, "venv_id", lambda v: "2000000000000000000")
    c = issue(1)
    old_usable = {"key": "o/r#1", "ts": 3e9, "usable": True, "base": False, "merge": True}
    old_rejected = {**old_usable, "usable": False, "why": "passes at base (not discriminating)"}
    assert rt.current_controls([old_usable], [c]) == {}
    assert rt.controls_todo([old_usable], [c]) == [(0, c)]
    assert set(rt.current_controls([old_rejected], [c])) == {"o/r#1"}  # stricter cannot revive it
    assert rt.controls_todo([old_rejected], [c]) == []


def test_pairs_on_issues_without_a_current_usable_control_do_not_count():
    rows = [row("o/r#1", "cursor", [], False), row("o/r#1", "cursor", ["x"], True)]
    rows += [row("o/r#2", "cursor", [], False), row("o/r#2", "cursor", ["x"], True)]
    assert rt.compare(rows, (), ("x",), valid_keys={"o/r#1"})["pairs"] == 1


def test_holm_keeps_a_tied_candidate_in_the_family():
    # X wins all five pairs, Y ties all five: X is adjusted over two candidates, not one.
    assert rt.holm({"x": 0.03125, "y": None}) == {"x": 0.0625, "y": None}
    assert rt.holm({"x": 0.03125}) == {"x": 0.03125}  # a one-candidate trial keeps m = 1


class _Done:
    def __init__(self, rc, out=b"", err=b""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def test_the_real_scorer_flags_exit_3_and_the_arm_is_retried_while_exit_1_is_evidence(monkeypatch):
    for rc, evidence in ((3, False), (1, True)):
        monkeypatch.setattr(subprocess, "run", lambda *a, _rc=rc, **k: _Done(_rc, "out", "err"))
        s = rt.score(rt.Path("."), ["pytest tests/test_a.py"], rt.Path("/venv"))
        assert s["scorer_error"] is (rc == 3)  # score() itself publishes the flag
        arm = {**row("o/r#1", "cursor", ["x"], s["pass"]), **s}
        assert rt.counts(arm) is evidence
        rows = [row("o/r#1", "cursor", [], False), arm]
        assert rt.compare(rows, (), ("x",))["pairs"] == (1 if evidence else 0)
        todo = rt.plan([(0, issue(1))], rows, [(), ("x",)], ["cursor"])
        assert bool(todo) is not evidence  # the scorer failure is run again


def test_the_scorer_keeps_coverage_off_without_unloading_pytest_cov(monkeypatch, tmp_path):
    # 2026-12-12: `-p no:cov` made every stall of five repos exit 4, because their addopts carry
    # `--cov=...`. With pytest-cov in the venv the scorer runs `--no-cov` instead; the row stays keyed
    # by the command as selected, so stored rows and fingerprints are unchanged.
    cmd = "python3 -m pytest -p no:cov tests/test_a.py"
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda c, **k: ran.append(c) or _Done(0, "", ""))
    v = tmp_path / "venv"
    s = rt.score(tmp_path, [cmd], v)  # no pytest-cov in the venv: runs as written
    (v / "lib" / "python3.12" / "site-packages" / "pytest_cov").mkdir(parents=True)
    s2 = rt.score(tmp_path, [cmd, "pytest tests/test_b.py"], v)
    assert ran == [cmd, "python3 -m pytest --no-cov tests/test_a.py", "pytest tests/test_b.py"]
    assert list(s["nodes"]) == [cmd] and list(s2["nodes"]) == [cmd, "pytest tests/test_b.py"]


def test_a_control_needs_a_clean_rejection_at_base():
    merge = {"pass": True, "scorer_error": False, "nodes": {"c": {"rc": 0}}}
    internal = {"pass": False, "scorer_error": True, "nodes": {"c": {"rc": 3}}}
    timeout = {"pass": False, "scorer_error": False, "nodes": {"c": {"rc": "timeout"}}}
    failing = {"pass": False, "scorer_error": False, "nodes": {"c": {"rc": 1}}}
    assert rt.control_verdict(internal, merge)[0] is False
    assert rt.control_verdict(timeout, merge)[0] is False
    assert rt.control_verdict(failing, merge) == (True, "ok")
    assert rt.control_verdict(failing, internal)[0] is False


def test_a_failed_test_download_stops_before_anything_is_overlaid(monkeypatch, tmp_path):
    tree = tmp_path / "tree"
    answers = iter([_Done(0, b"merged test"), _Done(1, b"", b"404")])
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: next(answers))
    with pytest.raises(RuntimeError, match="tests/b.py"):
        rt.overlay(tree, "o/r", "m1", ["tests/a.py", "tests/b.py"])
    assert not list(tree.rglob("*.py"))  # no mix of base and merged tests
    # the file that did arrive is cached, so a retry downloads only what is missing
    assert rt.blob_cache("o/r", "m1", "tests/a.py").read_bytes() == b"merged test"

    def stall(*a, **k):
        assert k.get("timeout") == rt.FETCH_TIMEOUT  # the wait is bounded
        raise subprocess.TimeoutExpired("gh", k.get("timeout"))

    monkeypatch.setattr(subprocess, "run", stall)
    with pytest.raises(RuntimeError, match="timed out"):
        rt.fetch_files("o/r", "m1", ["tests/c.py"])  # not cached above, so it is downloaded


def test_file_only_test_references_name_their_file():
    cmds = ["python3 -m pytest -p no:cov tests/test_widget.py", "pytest tests/test_b.py::t -q"]
    assert rt.test_files_named(cmds) == ["tests/test_b.py", "tests/test_widget.py"]


def test_a_generated_stall_never_replaces_the_log_of_a_real_one(monkeypatch, tmp_path):
    monkeypatch.setattr(rt, "DATA", tmp_path / "data")
    logs = tmp_path / "dispatch-logs"
    logs.mkdir()
    monkeypatch.setattr(rt, "DISPATCH_LOGS", logs)
    real_text = "=== 2026-12-02T00:00:00Z dispatch o/r#7\nthe real stall\n"
    (logs / "o__r_9.vibe.log").write_text(real_text)
    body = "## Acceptance Criteria\n- [ ] `pytest tests/test_a.py` passes\n"
    commits = (("c1", "01T00"), ("c2", "02T12"), ("c3", "04T00"))
    pr = {
        "merged": True,
        "mergeCommit": {"oid": "M"},
        "labels": {"nodes": []},
        "files": {"nodes": [{"path": "tests/test_a.py"}]},
        "commits": {
            "nodes": [
                {"commit": {"oid": oid, "committedDate": f"2026-12-{at}:00:00Z"}}
                for oid, at in commits
            ]
        },
        "closingIssuesReferences": {"nodes": [{"number": 7, "title": "t", "body": body}]},
        "comments": {"nodes": []},
    }
    rounds = tmp_path / "closer-rounds.jsonl"
    dispatches = [
        {"ts": "2026-12-02T00:00:00Z", "agent": "vibe"},
        {"ts": "2026-12-03T00:00:00Z", "agent": "codex"},
    ]
    rounds.write_text(
        "".join(
            json.dumps(
                {
                    "ts": d["ts"],
                    "items": [
                        {
                            "action": "repair-dispatch",
                            "target": "o/r#7",
                            "pr": 9,
                            "reason": rt.CONTINUATION_REASONS[0],
                            "repair": {"agent": d["agent"]},
                        }
                    ],
                }
            )
            + "\n"
            for d in dispatches
        )
    )
    payload = json.dumps({"data": {"repository": {"pullRequest": pr}}})
    monkeypatch.setattr(
        rt, "sh", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, payload, "")
    )
    closer = rt.select_closer_stalls(rounds, since="2026-12-01")
    assert len(closer) == 1

    key = "o/r#7"
    for name, stored in (
        ("controls", {"key": key, "usable": True}),
        ("arms", row(key, "cursor", [], False)),
    ):
        path = rt._f("opener", name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stored) + "\n")
    candidate = {**issue(7), "pr": 9, "base": "b", "merge": "M", "commands": ["pytest t.py"]}
    rt._f("opener", "cands").write_text(json.dumps([candidate]))
    runs = rt._f("opener", "runs") / rt.slug(key)
    runs.mkdir(parents=True)
    (runs / "cursor-none.diff").write_text("diff\n")
    (runs / "cursor-none.log").write_text("the generated attempt\n")
    generated = rt.select_attempt_stalls()
    assert len(generated) == 1

    (kept,) = rt.merge_sources(closer, generated)
    assert kept["source"] == "closer"
    kept_log = rt.Path(kept["stall"]["log"])
    gen_log = rt.Path(generated[0]["stall"]["log"])
    assert kept_log.read_text() == real_text
    assert gen_log.read_text() == "the generated attempt\n"
    assert kept_log.parent != gen_log.parent
    assert not kept_log.with_name("attempt.diff").exists()


def test_only_an_overwritten_stall_gets_a_new_arm_fingerprint(tmp_path):
    log = tmp_path / "previous.log"
    log.write_text("one")
    c = {**issue(1), "kind": "stall", "source": "closer", "stall": {"log": str(log)}}
    pre_change_inputs = {
        "base": None,
        "merge": None,
        "commands": None,
        "kind": "stall",
        "attempt": None,
        "title": c["title"],
        "body": c["body"],
        "stall": c["stall"],
        "block": rt.BLOCK_VERSION,
        "frozen": rt.SNAPSHOT_VERSION,
    }
    expected_unchanged = hashlib.sha256(
        json.dumps(pre_change_inputs, sort_keys=True).encode()
    ).hexdigest()[:16]
    control, untouched = rt.fingerprint(c), rt.arm_fingerprint(c)
    assert untouched == expected_unchanged
    log.write_text("two")
    assert rt.arm_fingerprint(c) == untouched  # no attempt.diff beside it: today's value stands

    (tmp_path / "attempt.diff").write_text("left by the old code")
    wrong_log = rt.arm_fingerprint(c)
    log.write_text("the real log, selected again")
    real_log = rt.arm_fingerprint(c)
    log.unlink()
    missing_log = rt.arm_fingerprint(c)
    assert len({untouched, wrong_log, real_log, missing_log}) == 4
    assert rt.fingerprint(c) == control  # a control never reads the log

    # A generated stall always keeps attempt.diff beside its log; its fingerprint is unchanged.
    log.write_text("generated attempt 1")
    attempt_case = {**c, "source": "attempt"}
    attempt_fp = rt.arm_fingerprint(attempt_case)
    log.write_text("generated attempt 2")
    assert rt.arm_fingerprint(attempt_case) == attempt_fp


def test_rows_count_only_under_the_current_environment_and_inputs(monkeypatch):
    monkeypatch.setattr(rt, "venv_id", lambda v: "5000000000")
    c = {**issue(1), "base": "b1", "merge": "m1", "commands": ["pytest t.py"]}
    fp, afp = rt.fingerprint(c), rt.arm_fingerprint(c)
    rows = [
        {**row("o/r#1", "cursor", [], True), "venv": "5000000000", "fp": afp},
        {**row("o/r#1", "cursor", ["x"], True), "venv": "4000000000", "fp": afp},  # older build
        {**row("o/r#1", "vibe", [], True), "venv": "5000000000", "fp": "other"},  # re-selected
        {**row("o/r#1", "muse", [], True), "started": 9.0 + rt.LEGACY_READ_BOUND},  # dated, after
        {**row("o/r#1", "gemini", [], True), "started": 8.0 + rt.LEGACY_READ_BOUND},  # read before
        {**row("o/r#1", "aider", [], True), "ts": 1e12},  # no evidence of when it ran
        {**row("o/r#9", "cursor", [], True), "venv": "5000000000", "fp": afp},  # not a candidate
    ]
    kept = rt.current_rows(rows, [c], inputs_since=9.0)
    assert [(r["agent"], r["arm"]) for r in kept] == [("cursor", "none"), ("muse", "none")]
    control = {"key": "o/r#1", "venv": "5000000000", "fp": fp, "usable": True, "base_nodes": {}}
    assert set(rt.current_controls([control], [c])) == {"o/r#1"}
    c2 = {**c, "commands": ["pytest u.py"]}
    assert rt.current_controls([control], [c2]) == {}
    # the brief's issue text: a new title or body retires old ARMS, never the control
    arm = {**row("o/r#1", "cursor", [], True), "venv": "5000000000", "fp": rt.arm_fingerprint(c)}
    assert rt.current_rows([arm], [c]) == [arm]
    for changed in ({**c, "title": "new title"}, {**c, "body": "new body"}):
        assert rt.current_rows([arm], [changed]) == []
        assert set(rt.current_controls([control], [changed])) == {"o/r#1"}


def test_a_crash_before_scoring_is_persisted_counts_toward_attempts_and_is_never_evidence(
    monkeypatch,
):
    monkeypatch.setattr(rt, "venv_id", lambda v: "5")
    c = {**issue(1), "base": "b1", "merge": "m1", "commands": ["pytest t.py"]}
    crash = rt.infra_row(0, c, "cursor", ("x",), RuntimeError("clone failed"))
    assert crash["infra_error"] and not rt.counts(crash)
    base = row("o/r#1", "cursor", [], False)
    assert rt.plan([(0, c)], [base, crash], [(), ("x",)], ["cursor"])  # one crash: retried
    assert not rt.plan([(0, c)], [base, crash, crash], [(), ("x",)], ["cursor"])  # two: done
    ok = row("o/r#1", "cursor", ["x"], True)
    assert rt.compare([base, crash, ok], (), ("x",))["better"] == 1  # the retry replaces it


def test_a_transport_failure_before_the_agent_never_uses_up_an_attempt(monkeypatch):
    # 2026-12-10: connection resets failed 19 of 22 arms in 14 minutes before any agent started;
    # each spent half its MAX_ATTEMPTS, so a second blip would have dropped the pair for good.
    monkeypatch.setattr(rt, "venv_id", lambda v: "5")
    c = {**issue(1), "base": "b1", "merge": "m1", "commands": ["pytest t.py"]}
    base = row("o/r#1", "cursor", [], False)
    net = rt.infra_row(0, c, "cursor", ("x",), rt.TransportError("overlay: t.py rc=1: reset"))
    assert net["transport"] and not rt.counts(net)
    many = [base] + [net] * (rt.MAX_ATTEMPTS + 2)
    assert rt.plan([(0, c)], many, [(), ("x",)], ["cursor"]) == [(0, "cursor", ("x",))]
    # A row written before the flag existed is recognised by its message.
    old = {k: v for k, v in net.items() if k != "transport"}
    old["infra_error"] = "['git', 'fetch', '-q', '--depth'] rc=128: error: RPC failed"
    assert rt.transport_failure(old)
    assert rt.plan([(0, c)], [base, old, old, old], [(), ("x",)], ["cursor"])
    # Any other crash still counts toward the bound.
    crash = rt.infra_row(0, c, "cursor", ("x",), RuntimeError("clone failed"))
    assert "transport" not in crash
    assert not rt.plan([(0, c)], [base, net, crash, crash], [(), ("x",)], ["cursor"])


def test_the_producers_raise_transport_only_for_network_failures(monkeypatch, tmp_path):
    monkeypatch.setattr(rt, "venv_id", lambda v: "5")
    c1 = {**issue(1), "base": "b1", "merge": "m1", "commands": ["pytest t.py"]}
    base1 = row("o/r#1", "cursor", [], False)

    def retried(exc: BaseException) -> bool:
        crash = rt.infra_row(0, c1, "cursor", ("x",), exc)
        return bool(rt.plan([(0, c1)], [base1, crash, crash], [(), ("x",)], ["cursor"]))

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Done(1, b"", b"TLS handshake timeout"))
    with pytest.raises(rt.TransportError) as net:
        rt.fetch_files("o/r", "m1", ["tests/a.py"])
    assert retried(net.value)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Done(1, b"", b"HTTP 404: Not Found"))
    with pytest.raises(RuntimeError) as got:
        rt.fetch_files("o/r", "m1", ["tests/a.py"])
    assert not isinstance(got.value, rt.TransportError)  # GitHub answered: an ordinary crash

    def stall(*a, **k):
        raise subprocess.TimeoutExpired("gh", k.get("timeout"))

    monkeypatch.setattr(subprocess, "run", stall)
    with pytest.raises(rt.TransportError) as slow_gh:
        rt.fetch_files("o/r", "m1", ["tests/a.py"])
    assert retried(slow_gh.value)

    def git(fail):
        def run(argv, cwd=None, env=None, timeout=600, check=True):
            if argv[:2] == ["git", "fetch"]:
                fail(argv, timeout)
            return _Done(0, "", "")

        return run

    def reset(argv, timeout):
        raise RuntimeError(f"{argv[:4]} rc=128: error: RPC failed; curl 56 Connection reset")

    def unpack(argv, timeout):
        raise RuntimeError(f"{argv[:4]} rc=128: fatal: unpack-objects failed")

    def slow(argv, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)

    for fail, transport in ((reset, True), (slow, True), (unpack, False)):
        monkeypatch.setattr(rt, "sh", git(fail))
        with pytest.raises(RuntimeError) as got:
            rt.provision("o/r", "b1", tmp_path / "t")
        assert isinstance(got.value, rt.TransportError) is transport, fail.__name__
        c = {**issue(1), "base": "b1", "merge": "m1", "commands": ["pytest t.py"]}
        monkeypatch.setattr(rt, "venv_id", lambda v: "5")
        crash = rt.infra_row(0, c, "cursor", ("x",), got.value)
        base = row("o/r#1", "cursor", [], False)
        retried = rt.plan([(0, c)], [base, crash, crash], [(), ("x",)], ["cursor"])
        assert bool(retried) is transport, fail.__name__


def test_legacy_rows_are_exempt_only_for_network_messages():
    timeout = "Command '['git', 'fetch', '-q', '--depth', '1', 'origin', 'e9d4']' timed out after 900 seconds"
    assert rt.transport_failure({"infra_error": timeout})
    assert rt.transport_failure({"infra_error": "['git', 'fetch', '-q'] rc=128: RPC failed"})
    assert not rt.transport_failure(
        {"infra_error": "['git', 'fetch', '-q'] rc=128: unpack-objects failed"}
    )
    assert not rt.transport_failure({"infra_error": "overlay: t.py rc=1: HTTP 404"})
    assert not rt.transport_failure({"infra_error": "clone failed: timed out"})


def test_legacy_timeouts_are_retried_and_a_path_is_never_a_diagnostic(monkeypatch):
    monkeypatch.setattr(rt, "venv_id", lambda v: "5")
    c = {**issue(1), "base": "b1", "merge": "m1", "commands": ["pytest t.py"]}
    base = row("o/r#1", "cursor", [], False)
    old = rt.infra_row(0, c, "cursor", ("x",), RuntimeError("x"))
    old["infra_error"] = (
        "Command '['git', 'fetch', '-q', '--depth', '1']' timed out after 900 seconds"
    )
    assert rt.plan([(0, c)], [base] + [old] * (rt.MAX_ATTEMPTS + 1), [(), ("x",)], ["cursor"])
    # A 404 on tests/test_ssl.py: "SSL" is in the PATH, not in what gh said.
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Done(1, b"", b"HTTP 404: Not Found"))
    with pytest.raises(RuntimeError) as got:
        rt.fetch_files("o/r", "m1", ["tests/test_ssl.py"])
    assert not isinstance(got.value, rt.TransportError)
    crash = rt.infra_row(0, c, "cursor", ("x",), got.value)
    assert not rt.transport_failure(crash)
    assert not rt.plan([(0, c)], [base, crash, crash], [(), ("x",)], ["cursor"])
    # git's wrapper for an HTTP 403 denial is not a network failure.
    denied = (
        "['git', 'fetch', '-q', '--depth'] rc=128: fatal: unable to access 'x': returned error: 403"
    )
    assert not rt.transport_failure({"infra_error": denied})


def _fake_launch(monkeypatch, tmp_path, build_command):
    import sys
    import types

    monkeypatch.setattr(rt, "DATA", tmp_path)
    monkeypatch.setattr(rt, "venv", lambda repo: tmp_path / "venv")
    monkeypatch.setattr(rt, "venv_id", lambda v: "5")
    monkeypatch.setattr(rt, "brief", lambda c, caps: "BRIEF")
    monkeypatch.setattr(rt, "fetch_files", lambda *a: {"tests/test_a.py": b"merged"})
    monkeypatch.setattr(rt, "provision", lambda repo, sha, dest: dest.mkdir(parents=True))
    monkeypatch.setattr(rt, "sh", lambda *a, **k: _Done(0))
    adapters = types.SimpleNamespace(build_command=build_command)
    dispatcher = types.SimpleNamespace(
        _path_prefix=lambda: ":", _agent_runtime_prelude=lambda a: "", _auth_prelude=lambda a: ""
    )
    monkeypatch.setitem(sys.modules, "adapters", adapters)
    monkeypatch.setitem(sys.modules, "dispatcher", dispatcher)
    return {**issue(1), "base": "b1", "merge": "m1", "commands": ["pytest tests/test_a.py"]}


def test_an_arm_whose_diff_is_empty_did_not_change_anything(monkeypatch, tmp_path):
    c = _fake_launch(monkeypatch, tmp_path, lambda *a, **k: ["agent"])

    # the agent made an empty commit: HEAD moved, the tree did not; git diff prints nothing
    def fake_run(argv, **k):
        is_git = isinstance(argv, list) and argv[0] == "git"
        return _Done(0, b"" if is_git else "", b"" if is_git else "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    r = rt.run_arm(0, c, "cursor", ("x",), ["tests/test_a.py"])
    assert r["changed"] is False and not rt.counts(r)
    assert (r["venv"], r["fp"]) == ("5", rt.arm_fingerprint(c))
    assert not (tmp_path / "runs" / "o__r#1" / "cursor-x").exists()


def test_every_process_an_arm_starts_reads_private_orchestrator_state(monkeypatch, tmp_path):
    # 2026-12-03: a trial arm on an Orchestrator issue wrote `test-capability` and `test-x` into the
    # machine's live ledger. The agent and the scorer must see only a private ledger, Brain and state.
    import rail_exercise

    assert set(rt.STATE_OVERRIDES) == set(rail_exercise.sandbox_overrides())
    c = _fake_launch(monkeypatch, tmp_path, lambda *a, **k: ["agent"])
    for name in rt.STATE_OVERRIDES:
        monkeypatch.setenv(name, "/live/" + name)
    for name in rt.STATE_DIRS:
        monkeypatch.setenv(name, "/live")
    seen = []

    def fake_run(argv, **k):
        is_git = isinstance(argv, list) and argv[0] == "git"
        if not is_git:
            seen.append(k.get("env"))
        return _Done(0, b"x" if is_git else "", b"" if is_git else "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rt.run_arm(0, c, "cursor", ("x",), ["tests/test_a.py"])
    tree = tmp_path / "runs" / "o__r#1" / "cursor-x"
    assert len(seen) == 2  # the agent launch and the scorer's one command
    for env in seen:
        assert env is not None
        assert not any(name in env for name in rt.STATE_OVERRIDES)
        assert all(env[name] == str(rt.state_dir(tree) / name) for name in rt.STATE_DIRS)
    assert not rt.state_dir(tree).exists()  # removed with the tree


def test_the_arm_clone_is_removed_when_launch_setup_fails(monkeypatch, tmp_path):
    def broken(*a, **k):
        raise RuntimeError("no such agent")

    c = _fake_launch(monkeypatch, tmp_path, broken)
    with pytest.raises(RuntimeError, match="no such agent"):
        rt.run_arm(0, c, "cursor", ("x",), ["tests/test_a.py"])
    assert not (tmp_path / "runs" / "o__r#1" / "cursor-x").exists()


def test_select_names_an_issue_whose_lookup_failed(monkeypatch, capsys):
    import json as _json

    import lane_hooks

    listing = _json.dumps({"n": 7, "t": "t", "b": "b", "c": "2026-11-01T00:00:00Z"})

    def fake_sh(argv, **k):
        if "graphql" in argv:
            raise RuntimeError("HTTP 502")
        return _Done(0, listing)

    monkeypatch.setattr(rt, "sh", fake_sh)
    monkeypatch.setattr(lane_hooks, "_issue_commands", lambda ctx: ["pytest tests/test_a.py"])
    failed: list[str] = []
    assert rt.select(["o/r"], failed=failed) == []
    assert failed and "o/r#7" in failed[0] and "HTTP 502" in failed[0]
    assert "o/r#7" in capsys.readouterr().err


def test_selftest_runs_hermetically(capsys):
    assert rt.main(["--selftest"]) == 0
    assert "checks passed" in capsys.readouterr().out


def test_a_legacy_row_is_dated_by_its_logs_and_checked_against_its_commands(monkeypatch, tmp_path):
    # Build and selection at t = 1000 s. A pair whose logs were created at 1500 s started under the
    # old build no matter when it was stamped; one created after 1000 s + LEGACY_READ_BOUND read the
    # current inputs and ran under the current build.
    monkeypatch.setattr(rt, "venv_id", lambda v: str(1000 * 10**9))
    c = {**issue(1), "base": "b1", "merge": "m1", "commands": ["pytest t.py"]}
    nodes = {"pytest t.py": {"rc": 0}}

    def pair(agent, started):
        r = {
            "key": "o/r#1",
            "idx": 0,
            "agent": agent,
            "ts": 9.0e9,  # stamped long after everything: not evidence
            "detail": {s: {"changed": True, "pass": True, "nodes": nodes} for s in "AB"},
        }
        return rt.legacy_arm_rows([r], started_of=lambda _r: started)

    inside = pair("cursor", 1500.0)
    after = pair("vibe", 1000.0 + rt.LEGACY_READ_BOUND)
    undated = pair("muse", None)
    kept = rt.current_rows(inside + after + undated, [c], inputs_since=1000.0)
    assert {r["agent"] for r in kept} == {"vibe"} and len(kept) == 2
    # scored on other commands than the issue names now: not this issue's evidence
    assert rt.current_rows(after, [{**c, "commands": ["pytest u.py"]}], inputs_since=1000.0) == []


def test_a_legacy_pair_is_dated_only_by_logs_that_belong_to_it(monkeypatch):
    r = {"key": "o/r#1", "agent": "cursor", "ts": 1000.0}
    logs: dict[str, tuple[float, float] | None] = {}
    monkeypatch.setattr(rt, "log_times", lambda path: logs.get(path.name))
    assert rt.legacy_started(r) is None  # no logs: no evidence
    logs["cursor-A.log"] = (100.0, 900.0)
    assert rt.legacy_started(r) is None  # one arm's log is not the pair's start
    logs["cursor-B.log"] = (200.0, 950.0)
    assert rt.legacy_started(r) == 100.0  # the earlier creation
    logs["cursor-B.log"] = (1500.0, 1600.0)  # recreated after the row was stamped
    assert rt.legacy_started(r) is None
    logs["cursor-B.log"] = (200.0, 1600.0)  # rewritten after the row was stamped
    assert rt.legacy_started(r) is None
    logs["cursor-B.log"] = (200.0, 1000.5)  # even half a second after: no tolerance
    assert rt.legacy_started(r) is None


def test_log_times_reads_creation_where_the_platform_keeps_it(tmp_path):
    import os as _os

    f = tmp_path / "x.log"
    f.write_text("x")
    got = rt.log_times(f)
    if getattr(_os.stat(f), "st_birthtime", None):
        assert got == (_os.stat(f).st_birthtime, _os.stat(f).st_mtime)
    else:  # Linux keeps no creation time: no evidence, never a guess
        assert got is None
    assert rt.log_times(tmp_path / "missing.log") is None


def test_a_legacy_row_must_point_at_its_own_issue_in_todays_selection(monkeypatch):
    monkeypatch.setattr(rt, "venv_id", lambda v: str(10**9))
    c0 = {**issue(1), "base": "b", "merge": "m", "commands": ["pytest t.py"]}
    c1 = {**issue(2), "base": "b", "merge": "m", "commands": ["pytest t.py"]}
    nodes = {"pytest t.py": {"rc": 0}}
    pair = {
        "key": "o/r#2",
        "idx": 1,
        "agent": "vibe",
        "ts": 9e9,
        "detail": {s: {"changed": True, "pass": True, "nodes": nodes} for s in "AB"},
    }
    rows = rt.legacy_arm_rows([pair], started_of=lambda _r: 1.0 + rt.LEGACY_READ_BOUND)
    assert len(rt.current_rows(rows, [c0, c1])) == 2
    assert rt.current_rows(rows, [c1, c0]) == []  # its index now names another issue


def test_a_crashed_control_is_retried_within_the_attempt_bound(monkeypatch):
    monkeypatch.setattr(rt, "venv_id", lambda v: "5")
    c = {**issue(1), "base": "b1", "merge": "m1", "commands": ["pytest t.py"]}
    fp = rt.fingerprint(c)
    crash = {
        "key": "o/r#1",
        "venv": "5",
        "fp": fp,
        "usable": False,
        "infra_error": True,
        # a crash that REACHED GitHub; a download timeout is a transport failure since 2026-12-10,
        # as for arms (#1662), and never uses up an attempt
        "why": "control error: overlay: tests/a.py rc=1: Not Found (HTTP 404)",
    }
    clean = {
        "key": "o/r#1",
        "venv": "5",
        "fp": fp,
        "usable": False,
        "why": "passes at base (not discriminating)",
    }
    assert rt.controls_todo([crash], [c]) == [(0, c)]  # one crash: retried
    assert rt.controls_todo([crash, crash], [c]) == []  # two: done
    # A download that never reached GitHub is not an attempt (as for an arm, #1662): retried always.
    timeout = {**crash, "why": "control error: overlay: tests/a.py timed out after 120s"}
    assert rt.controls_todo([timeout] * 3, [c]) == [(0, c)]
    assert rt.controls_todo([clean], [c]) == []  # a real verdict is never re-run
    legacy = {"key": "o/r#1", "ts": 1.0, "usable": False, "why": "control error: rc=128"}
    assert rt.controls_todo([legacy], [c]) == [(0, c)]  # old crash rows are recognised by text


def _fake_venv_tools(monkeypatch, tmp_path, *, bulk_rc, failing, pytest_ok):
    """venv() with every tool stubbed: `uv venv` creates the directory, installs answer by rule."""
    monkeypatch.setattr(rt, "VENVS", tmp_path)
    monkeypatch.setattr(rt, "_VALIDATED", set())
    src = tmp_path / "o__r-src"
    (src / ".git").mkdir(parents=True)
    (src / "pyproject.toml").write_text('[project]\ndependencies = ["good", "private-pkg"]\n')
    calls = []

    def fake_sh(argv, **k):
        calls.append(list(argv))
        if argv[:2] == ["uv", "venv"]:
            rt.Path(argv[-1]).mkdir(parents=True)
            return _Done(0)
        if argv[:3] == ["uv", "pip", "install"]:
            specs = argv[6:]
            return _Done(bulk_rc if len(specs) > 1 else int(specs[0] in failing))
        if argv[1:] == ["-I", "-c", "import pytest"]:
            # isolated, from the environment itself: a module in the caller's directory cannot
            # shadow the standard library (a select.py did, 2026-12-03)
            assert k.get("cwd") == str(rt.Path(argv[0]).parent.parent)
            return _Done(0 if pytest_ok() else 1)
        raise AssertionError(argv)

    monkeypatch.setattr(rt, "sh", fake_sh)
    return calls


def test_venv_names_packages_that_failed_and_marks_ready_only_with_pytest(
    monkeypatch, tmp_path, capsys
):
    _fake_venv_tools(
        monkeypatch, tmp_path, bulk_rc=1, failing={"private-pkg"}, pytest_ok=lambda: True
    )
    v = rt.venv("o/r")
    assert (v / ".replay-ready").exists()
    assert (v / ".replay-failed").read_text() == "private-pkg"
    assert "private-pkg" in capsys.readouterr().err
    _fake_venv_tools(monkeypatch, tmp_path / "b", bulk_rc=0, failing=set(), pytest_ok=lambda: False)
    with pytest.raises(RuntimeError, match="pytest is not importable"):
        rt.venv("o/r")
    assert not (tmp_path / "b" / "o__r" / ".replay-ready").exists()


def test_an_existing_environment_is_revalidated_and_rebuilt_without_pytest(monkeypatch, tmp_path):
    healthy = iter([False, True])  # the old environment fails the check; the rebuilt one passes
    calls = _fake_venv_tools(
        monkeypatch, tmp_path, bulk_rc=0, failing=set(), pytest_ok=lambda: next(healthy)
    )
    old = tmp_path / "o__r"
    old.mkdir()
    (old / ".replay-ready").write_text("before the readiness check")
    v = rt.venv("o/r")
    assert (v / ".replay-ready").read_text() != "before the readiness check"  # rebuilt
    assert any(c[:2] == ["uv", "venv"] for c in calls)
    n = len(calls)
    assert rt.venv("o/r") == v and len(calls) == n  # validated once per process


def test_a_crash_before_the_environment_existed_still_counts_toward_attempts(monkeypatch):
    # The crash happened before any venv was built for the repo (venv None): it is dated by its
    # start. Under the build that came AFTER it, it is another environment's attempt.
    c = {**issue(1), "base": "b1", "merge": "m1", "commands": ["pytest t.py"]}
    monkeypatch.setattr(rt, "venv_id", lambda v: None)
    crash = rt.infra_row(0, c, "cursor", ("x",), RuntimeError("venv build failed"))
    assert crash["venv"] is None and crash["started"] == crash["ts"]
    later, earlier = (
        str(int((crash["started"] + 60) * 1e9)),
        str(int((crash["started"] - 60) * 1e9)),
    )
    monkeypatch.setattr(rt, "venv_id", lambda v: earlier)
    assert rt.current_rows([crash], [c]) == [crash]  # the build predates it: its attempt counts
    monkeypatch.setattr(rt, "venv_id", lambda v: later)
    assert rt.current_rows([crash], [c]) == []  # rebuilt since: a fresh attempt


def test_a_built_environment_is_sealed_and_a_changed_one_is_rebuilt(monkeypatch, tmp_path):
    calls = _fake_venv_tools(
        monkeypatch, tmp_path, bulk_rc=0, failing=set(), pytest_ok=lambda: True
    )
    v = tmp_path / "o__r"
    site = v / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True)
    (site / "pkg.py").write_text("x = 1")
    (v / ".replay-ready").write_text("built")
    import os as _os

    old = (v / ".replay-ready").stat().st_mtime - 100
    _os.utime(site / "pkg.py", (old, old))
    assert rt.venv("o/r") == v and not any(c[:2] == ["uv", "venv"] for c in calls)
    assert not _os.access(site / "pkg.py", _os.W_OK)  # sealed: an agent cannot reinstall into it
    rt.unseal(v)
    (site / "__pycache__").mkdir()
    new = (v / ".replay-ready").stat().st_mtime + 100
    for pyc in (site / "__pycache__" / "pkg.cpython-312.pyc", site / "stray.pyc"):
        pyc.write_bytes(b"")  # bytecode written after the build is derived, not a change
        _os.utime(pyc, (new, new))
    assert rt.changed_after_build(v) == 0
    _os.utime(site / "pkg.py", (new, new))  # reinstalled after the build
    assert rt.changed_after_build(v) == 1
    monkeypatch.setattr(rt, "_VALIDATED", set())
    rt.venv("o/r")
    assert any(c[:2] == ["uv", "venv"] for c in calls)  # rebuilt, so its venv_id changes
    rt.unseal(v)  # let tmp_path clean up


def test_environments_live_with_the_trial_state_not_a_cache():
    # 2026-12-10: a disk sweep removed ~/.cache/orch-replay/venvs and every stored row stopped counting.
    assert rt.VENVS.parent == rt.DATA
    assert ".cache" not in rt.VENVS.parts


def test_concurrent_builders_of_one_repo_run_one_at_a_time(monkeypatch, tmp_path):
    import threading
    import time

    monkeypatch.setattr(rt, "VENVS", tmp_path)
    active, peak, calls = [0], [0], []
    guard = threading.Lock()

    def build(repo):
        with guard:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            calls.append(repo)
        time.sleep(0.05)
        with guard:
            active[0] -= 1
        return tmp_path / rt.slug(repo)

    monkeypatch.setattr(rt, "_venv", build)
    threads = [threading.Thread(target=rt.venv, args=("o/r",)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls == ["o/r"] * 4
    assert peak[0] == 1  # break demo: `venv` calling `_venv` without `repo_lock` makes this 4
    assert (tmp_path / "o__r.lock").exists()


def test_a_missing_environment_is_printed_with_the_evidence_it_holds_back():
    cands = [issue(1), issue(2), {**issue(3), "repo": "o/s"}]
    rows = [
        {"key": "o/r#1", "venv": "1"},
        {"key": "o/r#2", "venv": "1"},
        {"key": "o/s#3", "venv": "7"},
        {"key": "o/s#3", "venv": "8"},
    ]
    controls = [{"key": "o/r#1", "venv": "1"}, {"key": "o/s#3", "venv": "8"}]
    lines = rt.environment_status(cands, rows, controls, env_of={"o/r": None, "o/s": "8"}.get)
    assert lines[0].startswith("environments: 1 of 2 repos built")
    missing = [ln for ln in lines if "ENVIRONMENT MISSING o/r" in ln]
    assert missing and "2 arm rows and 1 controls stored" in missing[0]
    assert any("o/s: 1 of 2 arm rows and 0 of 1 controls" in ln for ln in lines)


def test_a_control_that_never_reached_github_does_not_use_an_attempt():
    # 2026-12-10 13:20-14:05Z: 37 of 40 controls failed on DNS/TLS timeouts before scoring anything.
    c = {**issue(1), "base": "b", "merge": "m", "commands": ["pytest t.py"]}
    tls = (
        "control error: ['gh', 'api', '--paginate', 'repos/o/r/pulls/2/files'] rc=1: "
        'Get "https://api.github.com/repos/o/r/pulls/2/files": net/http: TLS handshake timeout'
    )
    net = {"key": "o/r#1", "usable": False, "infra_error": True, "why": tls, "ts": 9e9}
    assert rt.control_transport(net)
    assert rt.control_transport({**net, "why": "control error: boom", "transport": True})
    gh_offline = "control error: ['gh', 'api', 'x'] rc=1: error connecting to api.github.com"
    assert rt.control_transport({**net, "why": gh_offline})
    limited = "control error: ['gh', 'api', 'x'] rc=1: gh: API rate limit exceeded for user ID 1."
    assert rt.control_transport({**net, "why": limited})
    tail = "control error: overlay: tests/a.py rc=1: 4:54:15 UTC. For more on scraping GitHub and"
    assert rt.control_transport({**net, "why": tail})
    # a 404, a failure while SCORING, and a path that only names ssl are ordinary crashes
    assert not rt.control_transport(
        {**net, "why": tls.replace("TLS handshake timeout", "HTTP 404")}
    )
    assert not rt.control_transport({**net, "why": "control error: pytest timed out after 600 s"})
    assert not rt.control_transport(
        {**net, "why": "control error: overlay: tests/test_ssl.py rc=1: Not Found (HTTP 404)"}
    )
    import unittest.mock as m

    with (
        m.patch.object(rt, "venv_id", lambda v: None),
        m.patch.object(rt, "matches", lambda *a, **k: True),
    ):
        assert rt.controls_todo([net] * 5, [c]) == [(0, c)]  # break demo: count it -> []
        crashed = {**net, "why": "control error: boom"}
        assert rt.controls_todo([crashed] * rt.MAX_ATTEMPTS, [c]) == []


def test_a_stall_arm_runs_with_live_github_blocked_and_says_so(monkeypatch, tmp_path):
    # 2026-12-10: a codex stall arm ran `gh pr view` on the stalled PR 62 times, reading how it ended.
    c = _fake_launch(monkeypatch, tmp_path, lambda *a, **k: ["agent"])
    monkeypatch.setattr(rt, "brief", lambda c, caps, agent="": "BRIEF")
    monkeypatch.setattr(rt, "start_tree", lambda c, tree: tree.mkdir(parents=True) or "b1")
    cmds = []

    def fake_run(argv, **k):
        if argv[:2] == ["bash", "-lc"]:
            cmds.append(argv[2])
        is_git = isinstance(argv, list) and argv[0] == "git"
        return _Done(0, b"" if is_git else "", b"" if is_git else "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    stall = {**c, "kind": "stall", "head": "h1"}
    r = rt.run_arm(0, stall, "codex", ("x",), ["tests/test_a.py"])
    assert r["net_block"] is True
    block = cmds[-1].split("agent")[0]
    assert "net-block/bin" in block and "GH_CONFIG_DIR=" in block and "unset GH_TOKEN" in block
    # an opener arm (another trial, its own conditions) is unchanged
    r = rt.run_arm(0, c, "codex", ("x",), ["tests/test_a.py"])
    assert "net_block" not in r and "net-block" not in cmds[-1]


def test_a_real_stall_arm_is_served_the_pr_as_it_stood_at_the_stall(monkeypatch, tmp_path):
    # 2026-12-10: real stalls rarely show a red test; the PR body's open checklist says what is left,
    # and 4 of 14 bodies changed after the stall. The arm reads the stall-time PR, never the live one.
    c = _fake_launch(monkeypatch, tmp_path, lambda *a, **k: ["agent"])
    order = []
    monkeypatch.setattr(rt, "capture_snapshot", lambda c: order.append("snapshot"))
    monkeypatch.setattr(rt, "brief", lambda c, caps, agent="": order.append("brief") or "BRIEF")
    monkeypatch.setattr(rt, "start_tree", lambda c, tree: tree.mkdir(parents=True) or "b1")
    cmds = []

    def fake_run(argv, **k):
        if argv[:2] == ["bash", "-lc"]:
            cmds.append(argv[2])
        is_git = isinstance(argv, list) and argv[0] == "git"
        return _Done(0, b"" if is_git else "", b"" if is_git else "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    real = {**c, "kind": "stall", "source": "closer", "stall_at": "2026-11-10T00:00:00Z"}
    r = rt.run_arm(0, real, "cursor", ("x",), ["tests/test_a.py"])
    assert order == ["snapshot", "brief"]
    assert r["pr_frozen"] is True and r["net_block"] is True
    block = cmds[-1].split("agent")[0]
    assert "net-block/frozen/" in block and "GH_CONFIG_DIR=" in block and "unset GH_TOKEN" in block
    shim = (tmp_path / "net-block" / "frozen" / "o__r#1" / "bin" / "gh").read_text()
    assert "rt.gh_answer(" in shim and "pr-snapshot.json" in shim


def test_a_login_shell_reaches_the_shim_through_the_owners_gh_logger(monkeypatch, tmp_path):
    # 2026-12-11/12: 2 of 15 frozen arm logs got "not authenticated" from the real gh. A login shell
    # re-reads the profile, which puts ~/.local/bin first again, and ~/.local/bin/gh is the owner's
    # call logger, which execs $GH_REAL_BIN. Simulated here: the block, then a profile that puts a
    # logger-shaped gh ahead of the shim. The call must still end at the shim.
    monkeypatch.setattr(rt, "DATA", tmp_path)
    logger_dir = tmp_path / "profile-bin"
    logger_dir.mkdir()
    (logger_dir / "gh").write_text(
        '#!/bin/sh\n[ "$GH_CALL_LOGGER" = off ] || echo LOGGED >&2\n'
        'exec "${GH_REAL_BIN:-/nonexistent/real-gh}" "$@"\n'
    )
    (logger_dir / "gh").chmod(0o755)
    profile = f'export PATH={shlex.quote(str(logger_dir))}:"$PATH"; '
    blk = rt.net_block_shell()
    monkeypatch.setattr(subprocess, "Popen", _REAL_POPEN)  # run() starts its process through Popen
    out = _REAL_RUN(["sh", "-c", blk + profile + "gh pr view 1"], capture_output=True, text=True)
    assert rt.NET_BLOCK_NOTE in out.stderr, out.stderr
    assert "LOGGED" not in out.stderr  # arm calls are not the owner's session calls


def test_rows_run_under_the_older_block_are_not_current(monkeypatch):
    real = {"repo": "o/r", "issue": 1, "kind": "stall", "source": "closer", "base": "b"}
    now = rt.arm_fingerprint(real)
    constructed = {**real, "source": "attempt"}  # runs under net_block_shell, the same block
    then = rt.arm_fingerprint(constructed)
    monkeypatch.setattr(rt, "BLOCK_VERSION", "1")
    assert rt.arm_fingerprint(real) != now
    assert rt.arm_fingerprint(constructed) != then


def _stall_case(tmp_path, monkeypatch):
    monkeypatch.setattr(rt, "DATA", tmp_path)
    c = {
        "kind": "stall",
        "source": "closer",
        "repo": "o/r",
        "issue": 1,
        "pr": 2,
        "base": "h1",
        "stall_at": "2026-11-10T00:00:00Z",
        "title": "t",
        "body": "b",
        "commands": ["python3 -m pytest tests/test_a.py"],
        "stall": {"pr_labels": []},
    }
    snap = {
        "version": rt.SNAPSHOT_VERSION,
        "number": 2,
        "head": "h1",
        "at": c["stall_at"],
        "body": "- [x] done\n- [ ] wire the reader",
        "checks": [
            {"name": "t1", "status": "COMPLETED", "conclusion": "FAILURE", "completedAt": "x"}
        ],
    }
    return c, snap


def test_the_snapshot_reaches_the_brief_and_the_preparers(monkeypatch, tmp_path):
    c, snap = _stall_case(tmp_path, monkeypatch)
    rt.snapshot_path(c).parent.mkdir(parents=True)
    rt.snapshot_path(c).write_text(json.dumps(snap))
    seen = []
    prep = {"x": lambda ctx: seen.append(ctx["stall"]["checks"]) or "X block"}
    template = "{target} {criteria}"
    text = rt.stall_brief(c, ["x"], "cursor", prep=prep, template=template)
    assert "- [ ] wire the reader" in text and "- [x] done" not in text
    assert "`python3 -m pytest tests/test_a.py` passes" in text
    assert "CI at this head: FAILURE; failing: t1" in text and "X block" in text
    assert seen == ["FAILURE"]
    # A snapshot of another PR or stall of the same issue is not this situation's.
    rt.snapshot_path(c).write_text(json.dumps({**snap, "head": "other"}))
    assert rt.load_snapshot(c) is None


def test_a_snapshot_read_that_fails_in_transit_is_never_cached_or_an_attempt(monkeypatch, tmp_path):
    c, _ = _stall_case(tmp_path, monkeypatch)

    def timeout(*a, **k):
        raise subprocess.TimeoutExpired(a[0], 1)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(rt.TransportError):
        rt._gh_bytes(["repos/o/r/compare/a...b"], "diff")
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: _Done(1, b"", b"gh: Server Error (HTTP 502)")
    )
    with pytest.raises(rt.TransportError):
        rt._gh_bytes(["repos/o/r/compare/a...b"], "diff")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Done(1, b"", b"Not Found (HTTP 404)"))
    assert rt._gh_bytes(["repos/o/r/actions/jobs/9/logs"], "log") is None
    # capture: the GraphQL read answers, the diff times out -> nothing is written, TransportError.
    answer = {
        "data": {
            "repository": {
                "pullRequest": {
                    "number": 2,
                    "title": "t",
                    "body": "b",
                    "createdAt": "2026-11-01T00:00:00Z",
                    "baseRefOid": "base0",
                    "userContentEdits": {"nodes": []},
                    "comments": {"totalCount": 0, "nodes": []},
                    "reviews": {"nodes": []},
                },
                "object": None,
            }
        }
    }
    monkeypatch.setattr(rt, "sh", lambda *a, **k: _Done(0, json.dumps(answer), ""))
    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(rt.TransportError):
        rt.capture_snapshot(c)
    assert not rt.snapshot_path(c).exists()
    row = rt.infra_row(0, c, "cursor", ("x",), rt.TransportError("overlay: snapshot diff"))
    assert row["transport"] is True
    # and the diff is taken from the base commit, not the branch
    calls = []
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **k: calls.append(argv) or _Done(0, b"D", b"")
    )
    snap = rt.capture_snapshot(c)
    assert any("compare/base0...h1" in " ".join(x) for x in calls) and snap["diff"] == "D"


def test_stall_commands_grade_real_stalls_unless_constructed_is_asked(monkeypatch, tmp_path):
    cands = [
        {"repo": "o/r", "issue": 1, "source": "closer"},
        {"repo": "o/r", "issue": 2, "source": "attempt"},
    ]
    monkeypatch.setattr(rt, "load_json", lambda p: list(cands))
    monkeypatch.setattr(rt, "load", lambda p: [])
    seen = []
    monkeypatch.setattr(rt, "_report_lines", lambda a, cs, ctl: seen.append(cs) or [])
    monkeypatch.setattr(rt, "controls_todo", lambda ctl, cs, since: seen.append(cs) or [])
    for argv in (["report", "--stalls", "--candidates", "x"], ["controls", "--stalls"]):
        rt.main(argv)
        rt.main(argv + ["--constructed"])
    assert [[x["issue"] for x in cs] for cs in seen] == [[1], [1, 2], [1], [1, 2]]
    assert len(cands) == 2  # the stored situations are untouched


def _cm(text, at):
    return {
        "author": {"login": "u"},
        "body": text,
        "createdAt": at,
        "userContentEdits": {"nodes": []},
    }


def test_comments_are_paged_through_the_stall_and_a_short_history_says_so(monkeypatch, tmp_path):
    c, _ = _stall_case(tmp_path, monkeypatch)
    page1 = {
        "totalCount": 3,
        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        "nodes": [_cm("one", "2026-11-09T00:00:00Z")],
    }
    page2 = {
        "pageInfo": {"hasNextPage": True, "endCursor": "c2"},
        "nodes": [_cm("two", "2026-11-09T01:00:00Z"), _cm("late", "2026-11-11T00:00:00Z")],
    }
    first = {
        "pullRequest": {
            "number": 2,
            "title": "t",
            "body": "b",
            "createdAt": "2026-11-01T00:00:00Z",
            "baseRefOid": "base0",
            "userContentEdits": {"nodes": []},
            "comments": page1,
            "reviews": {"nodes": []},
        },
        "object": None,
    }
    asked = []

    def fake_sh(argv, **k):
        asked.append(argv)
        body = (
            first if not any("after=" in a for a in argv) else {"pullRequest": {"comments": page2}}
        )
        return _Done(0, json.dumps({"data": {"repository": body}}), "")

    monkeypatch.setattr(rt, "sh", fake_sh)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Done(0, b"D", b""))
    snap = rt.capture_snapshot(c)
    assert [x["body"] for x in snap["comments"]] == ["one", "two"]
    assert len(asked) == 2 and not snap["comments_truncated"]  # stopped once past the stall
    rc, out = rt.gh_answer(["pr", "view", "--comments"], {**snap, "comments_truncated": True})
    assert rc == 0 and "only the first 2 comments are shown" in out


def test_run_grades_real_stalls_by_default_and_keeps_every_stored_row(monkeypatch, tmp_path):
    monkeypatch.setattr(rt, "DATA", tmp_path)
    cands = [
        {"repo": "o/r", "issue": 1, "source": "closer", "kind": "stall"},
        {"repo": "o/r", "issue": 2, "source": "attempt", "kind": "stall"},
    ]
    rt._f("stall", "cands").parent.mkdir(parents=True, exist_ok=True)
    rt._f("stall", "cands").write_text(json.dumps(cands))
    stored = [{"key": "o/r#1", "arm": "baseline"}, {"key": "o/r#2", "arm": "baseline"}]
    rt._f("stall", "arms").write_text("".join(json.dumps(r) + "\n" for r in stored))
    before = rt._f("stall", "arms").read_text()
    monkeypatch.setattr(rt, "environment_status", lambda *a: [])
    monkeypatch.setattr(
        rt,
        "current_controls",
        lambda ctl, cs, since: {f"{x['repo']}#{x['issue']}": {"usable": True} for x in cs},
    )
    monkeypatch.setattr(rt, "capture_snapshot", lambda x: None)
    monkeypatch.setattr(rt, "_report_lines", lambda *a: [])
    # This test is about which situations reach planning; the preflight has its own tests above.
    monkeypatch.setattr(rt, "preflight", lambda *a, **k: ([], {}))
    seen = []
    monkeypatch.setattr(rt, "plan", lambda usable, *a, **k: seen.append(usable) or [])
    base = ["run", "--stalls", "--candidates", "stall-watcher", "--agents", "cursor"]
    rt.main(base)
    rt.main(base + ["--constructed"])
    assert [[x["issue"] for _, x in u] for u in seen] == [[1], [1, 2]]
    assert rt._f("stall", "arms").read_text() == before


def test_the_scorer_pins_asyncio_loop_scope_only_where_the_plugin_is_installed(tmp_path):
    """2026-12-10: every Workflows stall control exited 3 (pytest-asyncio's configure-time warning
    under filterwarnings=error). The option goes only to an environment that has the plugin."""
    with_plugin, without = tmp_path / "a", tmp_path / "b"
    (with_plugin / "lib" / "python3.13" / "site-packages" / "pytest_asyncio").mkdir(parents=True)
    (without / "lib" / "python3.13" / "site-packages").mkdir(parents=True)
    tree = tmp_path / "tree"
    tree.mkdir()
    assert rt.ASYNCIO_SCOPE_OPT in rt.env_for(with_plugin, tree).get("PYTEST_ADDOPTS", "")
    assert "asyncio" not in rt.env_for(without, tree).get("PYTEST_ADDOPTS", "")


def _paged_pr(page1):
    return {
        "pullRequest": {
            "number": 2,
            "title": "t",
            "body": "b",
            "createdAt": "2026-11-01T00:00:00Z",
            "baseRefOid": "base0",
            "userContentEdits": {"nodes": []},
            "comments": page1,
            "reviews": {"nodes": []},
        },
        "object": None,
    }


def _page(n, k, more=True):
    return {
        "totalCount": 5000,
        "pageInfo": {"hasNextPage": more, "endCursor": f"c{k}"},
        "nodes": [_cm(f"p{k}-{i}", "2026-11-09T00:00:00Z") for i in range(n)],
    }


def test_a_later_comment_page_failing_writes_nothing_and_a_retry_recaptures(monkeypatch, tmp_path):
    c, _ = _stall_case(tmp_path, monkeypatch)
    fail = [True]

    def fake_sh(argv, **k):
        if not any("after=" in a for a in argv):
            return _Done(0, json.dumps({"data": {"repository": _paged_pr(_page(1, 1))}}), "")
        if fail[0]:
            raise subprocess.CalledProcessError(1, argv, "", "gh: Server Error (HTTP 502)")
        page2 = {"pullRequest": {"comments": _page(1, 2, more=False)}}
        return _Done(0, json.dumps({"data": {"repository": page2}}), "")

    monkeypatch.setattr(rt, "sh", fake_sh)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Done(0, b"D", b""))
    with pytest.raises(rt.TransportError):
        rt.capture_snapshot(c)
    assert not rt.snapshot_path(c).exists()
    fail[0] = False
    snap = rt.capture_snapshot(c)
    assert [x["body"] for x in snap["comments"]] == ["p1-0", "p2-0"]


def test_comment_paging_stops_at_its_page_cap_and_says_the_history_is_short(monkeypatch, tmp_path):
    c, _ = _stall_case(tmp_path, monkeypatch)
    asked = []

    def fake_sh(argv, **k):
        asked.append(argv)
        if not any("after=" in a for a in argv):
            return _Done(0, json.dumps({"data": {"repository": _paged_pr(_page(100, 1))}}), "")
        page = {"pullRequest": {"comments": _page(100, len(asked))}}
        return _Done(0, json.dumps({"data": {"repository": page}}), "")

    monkeypatch.setattr(rt, "sh", fake_sh)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Done(0, b"D", b""))
    snap = rt.capture_snapshot(c)
    assert len(asked) == rt.MAX_COMMENT_PAGES == 10
    assert len(snap["comments"]) == 1000 and snap["comments_truncated"]
    assert (
        "only the first 1000 comments are shown"
        in rt.gh_answer(["pr", "view", "--comments"], snap)[1]
    )


def test_a_short_snapshot_from_before_paging_is_recaptured(monkeypatch, tmp_path):
    c, snap = _stall_case(tmp_path, monkeypatch)
    rt.snapshot_path(c).parent.mkdir(parents=True)
    rt.snapshot_path(c).write_text(json.dumps({**snap, "comments_truncated": True}))
    assert rt.load_snapshot(c) is None  # cut short and never paged: read it again
    rt.snapshot_path(c).write_text(json.dumps({**snap, "comments_truncated": False}))
    assert rt.load_snapshot(c) is not None  # complete either way: kept
    rt.snapshot_path(c).write_text(
        json.dumps({**snap, "comments_truncated": True, "comments_paged": True})
    )
    assert rt.load_snapshot(c) is not None  # paged to the cap: kept, and says so


# ---------------------------------------------------------------------------------- preflight
# The 2026-12-10 trials ran ~2,000 arms on designs that could not give a verdict on their
# capabilities. These pin the three checks that would have refused them before any agent started.


def _prep_brief_only(ctx):
    """Mentions json in prose only; imports nothing."""
    return "Prove your tests catch the defect (deliberate break):\n- `pytest tests/test_a.py`"


def _prep_runs(ctx):
    import json  # the "capability's own code" for these tests

    return "notes: " + json.dumps({"t": ctx["target"]})


def _situation(i, body="Fix it."):
    return {"repo": "o/r", "issue": i, "title": f"t{i}", "body": body}


def test_mechanism_check_reads_imports_not_prose():
    prep = {"brief": _prep_brief_only, "runs": _prep_runs}
    eps = {"brief": "json.py", "runs": "json.py", "runner": "x.py"}
    assert rt.mechanism_check("brief", prep, [], eps)["status"] == "brief-only"
    assert rt.mechanism_check("runs", prep, [], eps)["status"] == "runs"
    assert rt.mechanism_check("runner", prep, ["runner"], eps)["status"] == "runs"
    assert rt.mechanism_check("runs", prep, [], {})["status"] == "unknown"  # no ledger
    assert rt.mechanism_check("absent", prep, [], eps)["status"] == "unknown"


def test_mechanism_check_counts_a_sibling_attribute_without_following_it(monkeypatch, tmp_path):
    (tmp_path / "attr_sibling.py").write_text(
        "import local_verify\n" "def repair_block():\n" "    return local_verify.source_paths\n"
    )
    entry = tmp_path / "preparer_entry.py"
    entry.write_text(
        "import attr_sibling\n" "def preparer(_ctx):\n" "    return attr_sibling.repair_block\n"
    )
    monkeypatch.setattr(rt, "__file__", str(tmp_path / "replay_trial.py"))
    monkeypatch.syspath_prepend(str(tmp_path))
    preparer = runpy.run_path(str(entry))["preparer"]

    used = rt._modules_used(preparer)
    assert "attr_sibling" in used
    assert "local_verify" not in used


def test_mechanism_check_ignores_reassigned_import_binding(monkeypatch, tmp_path):
    entry = tmp_path / "reassigned_preparer.py"
    entry.write_text(
        "def preparer(_ctx):\n"
        "    import break_premerge\n"
        "    break_premerge = lambda: 'x'\n"
        "    return break_premerge()\n"
    )
    monkeypatch.setattr(rt, "__file__", str(tmp_path / "replay_trial.py"))
    preparer = runpy.run_path(str(entry))["preparer"]
    eps = {"cap": "break_premerge.py"}
    assert rt.mechanism_check("cap", {"cap": preparer}, [], eps)["status"] == "brief-only"


def test_mechanism_check_ignores_shadowed_entrypoint_name(monkeypatch, tmp_path):
    entry = tmp_path / "shadowed_preparer.py"
    entry.write_text(
        "def preparer(_ctx):\n"
        "    import local_verify\n"
        "    local_verify = None\n"
        "    return 'x'\n"
    )
    monkeypatch.setattr(rt, "__file__", str(tmp_path / "replay_trial.py"))
    preparer = runpy.run_path(str(entry))["preparer"]
    eps = {"cap": "local_verify.py"}
    assert rt.mechanism_check("cap", {"cap": preparer}, [], eps)["status"] == "brief-only"


def test_mechanism_check_follows_a_local_from_import_alias_without_importing(monkeypatch, tmp_path):
    initialized = tmp_path / "initialized"
    (tmp_path / "replay_sibling.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(initialized)!r}).touch()\n"
        "def prepare():\n"
        "    import json\n"
        "    return json.dumps({})\n"
    )
    monkeypatch.setattr(rt, "__file__", str(tmp_path / "replay_trial.py"))
    monkeypatch.syspath_prepend(str(tmp_path))

    entry = tmp_path / "preparer.py"
    entry.write_text(
        "def preparer(_ctx):\n"
        "    from replay_sibling import prepare as alias\n"
        "    return alias()\n"
    )
    preparer = runpy.run_path(str(entry))["preparer"]

    assert rt._modules_used(preparer) == {"replay_sibling", "json"}
    assert not initialized.exists()


def _siblings(monkeypatch, tmp_path, files: dict[str, str]):
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    monkeypatch.setattr(rt, "__file__", str(tmp_path / "replay_trial.py"))
    monkeypatch.syspath_prepend(str(tmp_path))
    entry = tmp_path / "preparer_entry.py"
    entry.write_text("def preparer(_ctx):\n    import bridge\n    return bridge.prepare()\n")
    return runpy.run_path(str(entry))["preparer"]


def test_mechanism_check_records_the_module_of_a_module_level_from_import(monkeypatch, tmp_path):
    """bridge.py does `from leaf import work`; prepare() calls work(); work() imports nothing."""
    preparer = _siblings(
        monkeypatch,
        tmp_path,
        {
            "leaf.py": "def work():\n    return 'x'\n",
            "bridge.py": "from leaf import work\ndef prepare():\n    return work()\n",
        },
    )
    assert "leaf" in rt._modules_used(preparer)


def test_mechanism_check_does_not_follow_a_name_shadowed_by_a_local_lambda(monkeypatch, tmp_path):
    files = {
        "leaf.py": "def work():\n    return 'x'\n",
        "bridge.py": (
            "def check():\n    import leaf\n    return leaf.work()\n"
            "def prepare():\n    check = lambda: 'notes'\n    return check()\n"
        ),
    }
    assert "leaf" not in rt._modules_used(_siblings(monkeypatch, tmp_path, files))
    files["bridge.py"] = files["bridge.py"].replace("    check = lambda: 'notes'\n", "")
    assert "leaf" in rt._modules_used(_siblings(monkeypatch, tmp_path, files))


def test_mechanism_check_reads_calls_inside_try_blocks(monkeypatch, tmp_path):
    files = {
        "leaf.py": "def work():\n    return 'x'\n",
        "bridge.py": (
            "import leaf\ndef prepare():\n    try:\n        return leaf.work()\n"
            "    except ValueError:\n        return None\n"
        ),
    }
    assert "leaf" in rt._modules_used(_siblings(monkeypatch, tmp_path, files))


def test_mechanism_check_says_unknown_when_a_sibling_cannot_be_read(monkeypatch, tmp_path):
    """An existing sibling that does not parse is an inspection failure, never 'brief-only'."""
    preparer = _siblings(
        monkeypatch,
        tmp_path,
        {
            "leaf.py": "def work(:\n",
            "bridge.py": "from leaf import work\ndef prepare():\n    return work()\n",
        },
    )
    got = rt.mechanism_check("cap", {"cap": preparer}, [], {"cap": "other.py"})
    assert got["status"] == "unknown"
    assert "leaf.py" in got["detail"]


def test_mechanism_check_on_the_live_preparers():
    """The real preparers. deliberate-break-verifier's restarted preparer (#1755) reaches local_verify
    only through a sibling module (lane_hooks -> break_premerge.repair_block -> finding ->
    local_verify.source_paths); runtime-ac-checks' is still the paragraph its 2026-12-10 replay tested.
    """
    import lane_hooks

    eps = {
        "deliberate-break-verifier": "local_verify.py",
        "runtime-ac-checks": "runtime_ac_gate.py",
        "repo-playbook": "repo_knowledge.py",
    }
    prep, runners = lane_hooks.PREPARERS, lane_hooks.ARM_RUNNERS
    assert rt.mechanism_check("deliberate-break-verifier", prep, runners, eps)["status"] == "runs"
    assert rt.mechanism_check("runtime-ac-checks", prep, runners, eps)["status"] == "brief-only"
    assert rt.mechanism_check("repo-playbook", prep, runners, eps)["status"] == "runs"


def test_contamination_counts_the_instruction_already_in_the_control():
    prep = {"brief": _prep_brief_only}
    carried = [
        _situation(i, "## Tasks\n- [ ] Deliberate break -> revert, shown in the PR")
        for i in range(3)
    ]
    clean = [_situation(10 + i) for i in range(2)]
    got = rt.contamination_check(
        "brief", carried + clean, (), prep, {"brief": r"(?i)deliberate[- ]?break"}
    )
    assert (got["applicable"], got["instruction"], got["contaminated"]) == (5, 3, 3)
    # No marker: content decides, and only when ALL of the block's `code` spans are already there.
    named = [_situation(i, "Run `pytest tests/test_a.py` to check.") for i in range(2)]
    got = rt.contamination_check("brief", named + clean, (), prep, {})
    assert (got["content"], got["contaminated"], got["marker"]) == (2, 2, None)


def test_keep_power_is_zero_past_the_ceiling_and_grows_with_pairs():
    assert (
        rt.keep_power(100, 0.95, 0.12) == 0.0
    )  # 5-point ceiling: neither the effect nor the bar fits
    powers = [rt.keep_power(n, 0.59, 0.124) for n in (30, 60, 120)]
    assert powers == sorted(powers) and powers[-1] > 0.95
    # The bar's own property: a true uplift exactly AT the bar is kept about half the time, at any size.
    assert 0.4 < rt.keep_power(400, 0.59, 0.124, effect=rt.KEEP_UPLIFT) < 0.6
    assert rt.pairs_needed(0.59, 0.124) == 40
    assert rt.pairs_needed(0.85, 0.124) is None  # a 15-point ceiling cannot hold a +20 effect


def _rows(keys, arm_caps, passes):
    return [row(k, "a", arm_caps, p) for k, p in zip(keys, passes)]


def test_baseline_only_measures_a_fresh_trial(monkeypatch, tmp_path, capsys):
    """End-to-end ``run --baseline-only`` workflow; fails on pre-fix code with ``runs to do: 0``.

    Verified on parent ``baa39294^``: same checkout exercise as
    ``test_plan_baseline_only_schedules_sixty_runs_with_one_arm``; this test's scheduling assertion
    fails while preflight still reports an unmeasured baseline."""
    import adapters
    import dispatcher

    # Run the real arm executor and scorer against a local repository and a scripted worker.
    def local_run(argv, **kwargs):
        if isinstance(argv, list) and argv[:2] == ["bash", "-lc"]:
            argv = ["/bin/bash", "-c", argv[2]]
        return _REAL_RUN(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _REAL_POPEN)
    monkeypatch.setattr(subprocess, "run", local_run)
    monkeypatch.delenv("ORCH_CAPABILITY_HEARTBEATS", raising=False)
    monkeypatch.setattr(rt, "DATA", tmp_path / "trial")
    monkeypatch.setattr(rt, "VENVS", rt.DATA / "venvs")
    venv = rt.VENVS / rt.slug("o/r")
    venv.mkdir(parents=True)
    (venv / ".replay-ready").touch()
    monkeypatch.setattr(rt, "venv", lambda repo: venv)
    monkeypatch.setattr(
        rt, "preparers", lambda: {"base": lambda ctx: "base brief", "runs": _prep_runs}
    )
    monkeypatch.setattr(rt, "capability_entrypoints", lambda: {"runs": "json.py"})
    monkeypatch.setattr(
        adapters, "build_command", lambda *a, **k: ["/bin/sh", "-c", "echo 0 > answer"]
    )
    monkeypatch.setattr(dispatcher, "_path_prefix", lambda: ":")
    monkeypatch.setattr(dispatcher, "_agent_runtime_prelude", lambda agent: "")
    monkeypatch.setattr(dispatcher, "_auth_prelude", lambda agent: "")
    repo = tmp_path / "fixture"
    repo.mkdir()
    rt.sh(["git", "init", "-q", "--template="], cwd=repo)
    rt.sh(
        ["git", "commit", "-qm", "fixture base", "--allow-empty", "--no-gpg-sign"],
        cwd=repo,
        env={
            "GIT_AUTHOR_NAME": "Replay",
            "GIT_AUTHOR_EMAIL": "replay@example.test",
            "GIT_COMMITTER_NAME": "Replay",
            "GIT_COMMITTER_EMAIL": "replay@example.test",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        },
    )
    base = rt.sh(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()

    def provision_local(_repo, _sha, dest):
        rt.sh(["git", "clone", "-q", "--template=", "--", str(repo), str(dest)])
        return dest

    monkeypatch.setattr(rt, "provision", provision_local)
    monkeypatch.setattr(
        rt, "fetch_files", lambda *a: {"check.sh": b'test "$(cat answer)" = "$1"\n'}
    )

    situations = []
    for i in range(60):
        command = f"/bin/sh check.sh {i % 2}"
        c = dict(_situation(i), base=base, merge="fixture-merge", commands=[command])
        situations.append(c)
        rt.append(
            rt._f(c, "controls"),
            {
                "key": f"o/r#{i}",
                "usable": True,
                "base_nodes": {command: 1},
                "test_files": ["check.sh"],
                "venv": rt.venv_id(venv),
                "fp": rt.fingerprint(c),
            },
        )
    rt._f("opener", "cands").write_text(json.dumps(situations))
    assert rt.arm_rows() == []
    baseline = ["--baseline", "base"]
    preflight = ["preflight", *baseline, "--candidates", "runs"]
    assert rt.main(preflight) == 3
    assert "UNMEASURED (0 of 10 judged baseline runs)" in capsys.readouterr().out

    assert rt.main(["run", "--baseline-only", *baseline, "--agents", "cursor"]) == 0
    output = capsys.readouterr().out
    assert "runs to do: 60" in output, output
    rows = rt.arm_rows()
    assert len(rows) == 60
    assert {r["key"] for r in rows} == {f"o/r#{i}" for i in range(60)}
    assert all(r["arm"] == "base" and r["rc"] == 0 and rt.counts(r) for r in rows)
    assert rt.main(preflight) == 0
    output = capsys.readouterr().out
    assert "base rate 0.50 from 60 judged baseline runs" in output
    assert "runs: PASS" in output


def test_preflight_refuses_each_design_flaw_and_an_accepted_reason_clears_one():
    sits = [_situation(i, "Deliberate break -> revert.") for i in range(60)]
    keys = [f"o/r#{i}" for i in range(60)]
    rows = _rows(keys, [], [i % 2 == 0 for i in range(60)])  # base rate 0.50 from 60 runs
    prep = {"brief": _prep_brief_only, "runs": _prep_runs}
    kw = dict(prep=prep, runners=[], entrypoints={"brief": "json.py", "runs": "json.py"})
    lines, refused = rt.preflight(
        sits, rows, [], ["brief", "runs"], markers={"brief": r"(?i)deliberate"}, **kw
    )
    assert refused == {"brief": ["mechanism", "contamination"]}, lines
    assert any("runs: PASS" in line for line in lines)
    accepted = {("brief", "mechanism"): "the brief IS the capability under test here"}
    _, refused = rt.preflight(
        sits, rows, [], ["brief"], markers={"brief": r"(?i)deliberate"}, accepted=accepted, **kw
    )
    assert refused == {"brief": ["contamination"]}
    # Too few pairs, and a base rate nobody measured, are both refusals on reachability.
    _, refused = rt.preflight(sits[:12], rows[:12], [], ["runs"], markers={}, **kw)
    assert refused == {"runs": ["reachability"]}
    _, refused = rt.preflight(sits, rows[:5], [], ["runs"], markers={}, **kw)
    assert refused == {"runs": ["reachability"]}


def test_accept_needs_a_known_check_and_a_real_reason():
    got = rt.parse_accepted(["x:mechanism:the paragraph is what ships at this hook"])
    assert got == {("x", "mechanism"): "the paragraph is what ships at this hook"}
    for bad in ["x:mechanism:ok", "x:vibes:a reason that is long enough here", "x"]:
        with pytest.raises(SystemExit):
            rt.parse_accepted([bad])


def test_run_stops_on_a_preflight_refusal_before_planning(monkeypatch):
    monkeypatch.setattr(rt, "load_json", lambda path: [_situation(1)])
    monkeypatch.setattr(rt, "load", lambda path: [])
    monkeypatch.setattr(rt, "current_controls", lambda *a, **k: {"o/r#1": {"usable": True}})
    monkeypatch.setattr(rt, "arm_rows", lambda *a, **k: [])
    monkeypatch.setattr(rt, "environment_status", lambda *a, **k: [])
    monkeypatch.setattr(rt, "preflight", lambda *a, **k: (["preflight"], {"x": ["mechanism"]}))

    def never(*a, **k):
        raise AssertionError("planned a run past a preflight refusal")

    monkeypatch.setattr(rt, "plan", never)
    assert rt.main(["run", "--candidates", "x", "--agents", "cursor"]) == 3
    assert rt.main(["preflight", "--candidates", "x"]) == 3


def test_stall_verdict_counts_a_side_that_changed_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(rt, "DATA", tmp_path)
    rows = []
    # 30 changed pairs: 10 better, 20 concordant -> KEEP/BIND (+33.3 points, Holm p 0.0010).
    for i in range(1, 11):
        rows.append(row(f"o/r#{i}", "cursor", [], False, changed=True))
        rows.append(row(f"o/r#{i}", "cursor", ["stall-watcher"], True, changed=True))
    for i in range(11, 31):
        rows.append(row(f"o/r#{i}", "cursor", [], True, changed=True))
        rows.append(row(f"o/r#{i}", "cursor", ["stall-watcher"], True, changed=True))
    # 10 pairs where the plain side changes code and passes, and the helper changes nothing and fails.
    for i in range(31, 41):
        rows.append(row(f"o/r#{i}", "cursor", [], True, changed=True))
        rows.append(row(f"o/r#{i}", "cursor", ["stall-watcher"], False, changed=False))

    with_no_change = rt.compare(rows, (), ("stall-watcher",), count_no_change=True)
    assert (
        with_no_change["pairs"],
        with_no_change["better"],
        with_no_change["worse"],
        with_no_change["infra"],
    ) == (40, 10, 10, 0)
    changed_only = rt.compare(rows, (), ("stall-watcher",))
    assert (
        changed_only["pairs"],
        changed_only["better"],
        changed_only["worse"],
        changed_only["infra"],
    ) == (30, 10, 0, 10)

    lines = rt.stall_report(rows, [], ["stall-watcher"])
    assert lines[0].startswith(
        "closer:stall replay stall-watcher [all pairs]: NO UPLIFT IN THIS REPLAY (uplift +0.0 points)"
    ), lines[:4]
    assert lines[2].startswith(
        "  changed pairs only (beside, not graded): KEEP/BIND (uplift +33.3 points,"
    ), lines[:4]


def test_stall_verdict_still_leaves_out_infra_failures(monkeypatch, tmp_path):
    monkeypatch.setattr(rt, "DATA", tmp_path)
    rows = [
        # Pair 1: both changed -> counted in both views.
        row("o/r#1", "cursor", [], False, changed=True),
        row("o/r#1", "cursor", ["stall-watcher"], True, changed=True),
        # Pair 2: helper changed nothing cleanly -> counted in stall verdict only.
        row("o/r#2", "cursor", [], True, changed=True),
        row("o/r#2", "cursor", ["stall-watcher"], False, changed=False),
        # Pair 3: helper failed with infra_error -> never counted.
        row("o/r#3", "cursor", [], True, changed=True),
        {
            **row("o/r#3", "cursor", ["stall-watcher"], False, changed=False),
            "infra_error": "agent crashed",
        },
        # Pair 4: baseline failed with infra_error -> never counted.
        {**row("o/r#4", "cursor", [], False, changed=True), "infra_error": "timeout"},
        row("o/r#4", "cursor", ["stall-watcher"], True, changed=True),
        # Pair 5: scorer_error flag -> never counted.
        row("o/r#5", "cursor", [], True, changed=True),
        {**row("o/r#5", "cursor", ["stall-watcher"], False, changed=False), "scorer_error": True},
        # Pair 6: legacy pytest rc=3 scorer error -> never counted.
        row("o/r#6", "cursor", [], True, changed=True),
        {
            **row("o/r#6", "cursor", ["stall-watcher"], False, changed=False),
            "nodes": {"pytest t.py": {"rc": 3}},
        },
    ]

    out = rt.compare(rows, (), ("stall-watcher",), count_no_change=True)
    assert (out["pairs"], out["better"], out["worse"], out["infra"]) == (2, 1, 1, 4)

    lines = rt.stall_report(rows, [], ["stall-watcher"])
    assert lines[0].startswith(
        "closer:stall replay stall-watcher [all pairs]: SHORT (2 of 30 pairs)"
    ), lines[:4]
    assert lines[2].startswith(
        "  changed pairs only (beside, not graded): SHORT (1 of 30 pairs)"
    ), lines[:4]

    # Retried arm precedence under count_no_change=True:
    # clean no-change replaces an infra_error, and a clean changed retry replaces a clean no-change.
    retry_rows = [
        row("o/r#7", "cursor", [], True, changed=True),
        {**row("o/r#7", "cursor", ["stall-watcher"], False, changed=False), "infra_error": "boom"},
        row("o/r#7", "cursor", ["stall-watcher"], False, changed=False),
        row("o/r#8", "cursor", [], False, changed=True),
        row("o/r#8", "cursor", ["stall-watcher"], False, changed=False),
        row("o/r#8", "cursor", ["stall-watcher"], True, changed=True),
    ]
    retried = rt.compare(retry_rows, (), ("stall-watcher",), count_no_change=True)
    assert (retried["pairs"], retried["better"], retried["worse"], retried["infra"]) == (2, 1, 1, 0)


def test_the_budget_comes_from_the_headers_of_a_real_request(monkeypatch, tmp_path, capsys):
    import gh_capacity

    monkeypatch.setattr(subprocess, "run", _REAL_RUN)
    monkeypatch.setattr(subprocess, "Popen", _REAL_POPEN)
    monkeypatch.setattr(rt, "_rate_core", _REAL_RATE_CORE)
    monkeypatch.setattr(gh_capacity, "HANDOFF", tmp_path)
    monkeypatch.setattr(gh_capacity, "GH_LEDGER", tmp_path / "gh-rate-ledger.ndjson")
    getattr(rt, "_reset_rate_core_cache", lambda: None)()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls_log = tmp_path / "gh-calls.log"
    count_file = tmp_path / "user-count"
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"calls = pathlib.Path({str(calls_log)!r})\n"
        f"counter = pathlib.Path({str(count_file)!r})\n"
        "args = sys.argv[1:]\n"
        "with calls.open('a', encoding='utf-8') as fh:\n"
        "    fh.write(' '.join(args) + '\\n')\n"
        "if 'rate_limit' in args:\n"
        "    if '-q' in args or '--jq' in args:\n"
        "        print(json.dumps({'remaining': 3530, 'limit': 5000, 'reset': 1120}))\n"
        "    else:\n"
        "        print(json.dumps({'resources': {'core': {'remaining': 3530, 'limit': 5000, 'reset': 1120}}}))\n"
        "    sys.exit(0)\n"
        "n = int(counter.read_text()) + 1 if counter.exists() else 1\n"
        "counter.write_text(str(n))\n"
        "if n == 1:\n"
        "    print('HTTP/2 200\\n'\n"
        "          'x-ratelimit-limit: 5000\\n'\n"
        "          'x-ratelimit-remaining: 0\\n'\n"
        "          'x-ratelimit-reset: 1120\\n'\n"
        "          'x-ratelimit-resource: core\\n\\n'\n"
        '          \'{"login": "tester"}\')\n'
        "    sys.exit(0)\n"
        "print('HTTP/2 200\\n'\n"
        "      'x-ratelimit-limit: 5000\\n'\n"
        "      'x-ratelimit-remaining: 4999\\n'\n"
        "      'x-ratelimit-reset: 4720\\n'\n"
        "      'x-ratelimit-resource: core\\n\\n'\n"
        '      \'{"login": "tester"}\')\n',
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")

    clock = [1000.0]
    waits: list[float] = []

    def snooze(seconds: float) -> None:
        waits.append(seconds)
        clock[0] += seconds

    remaining = rt.await_api_budget(sleep=snooze, now=lambda: clock[0])
    err = capsys.readouterr().err
    calls = calls_log.read_text(encoding="utf-8").splitlines()

    assert waits == [125.0]
    assert remaining == 4999
    assert calls and all("rate_limit" not in call for call in calls)
    assert 'gh_capacity.measure("core") real-call headers' in err


def test_rate_core_counts_http_refusal_as_zero_until_lift_time(monkeypatch, tmp_path, capsys):
    import gh_capacity

    monkeypatch.setattr(subprocess, "run", _REAL_RUN)
    monkeypatch.setattr(subprocess, "Popen", _REAL_POPEN)
    monkeypatch.setattr(rt, "_rate_core", _REAL_RATE_CORE)
    monkeypatch.setattr(gh_capacity, "HANDOFF", tmp_path)
    monkeypatch.setattr(gh_capacity, "GH_LEDGER", tmp_path / "gh-rate-ledger.ndjson")
    rt._reset_rate_core_cache()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    count_file = tmp_path / "refusal-count"
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        f"counter = pathlib.Path({str(count_file)!r})\n"
        "n = int(counter.read_text()) + 1 if counter.exists() else 1\n"
        "counter.write_text(str(n))\n"
        "if n == 1:\n"
        "    print('HTTP/2 403\\n'\n"
        "          'x-ratelimit-limit: 5000\\n'\n"
        "          'x-ratelimit-remaining: 4800\\n'\n"
        "          'x-ratelimit-reset: 4600\\n'\n"
        "          'retry-after: 90\\n'\n"
        "          'x-ratelimit-resource: core\\n\\n'\n"
        '          \'{"message": "You have exceeded a secondary rate limit."}\')\n'
        "    sys.exit(1)\n"
        "print('HTTP/2 200\\n'\n"
        "      'x-ratelimit-limit: 5000\\n'\n"
        "      'x-ratelimit-remaining: 4999\\n'\n"
        "      'x-ratelimit-reset: 4600\\n'\n"
        "      'x-ratelimit-resource: core\\n\\n'\n"
        '      \'{"login": "tester"}\')\n',
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")

    clock = [1000.0]
    waits: list[float] = []

    def snooze(seconds: float) -> None:
        waits.append(seconds)
        clock[0] += seconds

    remaining = rt.await_api_budget(sleep=snooze, now=lambda: clock[0])
    err = capsys.readouterr().err

    assert waits == [95.0]
    assert remaining == 4999
    assert 'gh_capacity.measure("core") real-call refusal' in err


def test_rate_core_throttles_measure_to_once_a_minute_and_counts_refusal_as_zero(
    monkeypatch, tmp_path
):
    import gh_capacity

    monkeypatch.setattr(rt, "_rate_core", _REAL_RATE_CORE)
    monkeypatch.setattr(gh_capacity, "HANDOFF", tmp_path)
    monkeypatch.setattr(gh_capacity, "GH_LEDGER", tmp_path / "gh-rate-ledger.ndjson")
    rt._reset_rate_core_cache()

    calls: list[tuple[str, float | None]] = []
    answers = iter(
        [
            {
                "how": "real call",
                "verdict": "ok",
                "detail": "HTTP 200",
                "row": {"remaining": 2500, "reset": 4600},
            },
            {
                "how": "real call",
                "verdict": "rate_limited",
                "detail": "HTTP 403: secondary rate limit",
                "row": {"remaining": None, "reset": None, "limited_until": 1150},
            },
        ]
    )

    def fake_measure(resource: str, *, runner=None, now=None, timeout_s=10):
        calls.append((resource, now))
        return next(answers)

    monkeypatch.setattr(gh_capacity, "measure", fake_measure)
    monkeypatch.setattr(
        gh_capacity,
        "probe",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("probe() must not be called")),
    )

    assert rt._rate_core(now=1000.0) == (2500, 4600.0)
    assert rt._rate_core(now=1030.0) == (2500, 4600.0)
    assert rt._rate_core(now=1059.9) == (2500, 4600.0)
    assert len(calls) == 1
    assert rt._rate_core(now=1060.0) == (0, 1150.0)
    assert len(calls) == 2
    assert calls == [("core", 1000.0), ("core", 1060.0)]


def test_await_api_budget_stops_trial_after_third_wait_and_keeps_what_was_read(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(rt, "DATA", tmp_path / "data")

    assert issubclass(rt.ApiBudgetExhausted, BaseException)
    assert not issubclass(rt.ApiBudgetExhausted, Exception)

    waits: list[float] = []
    with pytest.raises(rt.ApiBudgetExhausted, match="stopping trial"):
        rt.await_api_budget(
            read=lambda: (25, 1060.0),
            sleep=waits.append,
            now=lambda: 1000.0,
            windows=3,
        )
    assert waits == [65.0, 65.0, 65.0]
    err = capsys.readouterr().err
    assert "custom reader" in err and "stopping trial" in err

    # fetch_files keeps blobs already downloaded when a subsequent file stops on budget exhaustion.
    fetched = [0]

    def budget_then_stop():
        fetched[0] += 1
        if fetched[0] == 2:
            raise rt.ApiBudgetExhausted("exhausted on second file")
        return 2000

    monkeypatch.setattr(rt, "await_api_budget", budget_then_stop)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Done(0, b"first-blob", b""))
    with pytest.raises(rt.ApiBudgetExhausted):
        rt.fetch_files("o/r", "m1", ["tests/a.py", "tests/b.py"])
    assert rt.blob_cache("o/r", "m1", "tests/a.py").read_bytes() == b"first-blob"

    # Real run_controls propagates ApiBudgetExhausted without writing a bogus infra control row.
    monkeypatch.setattr(rt, "venv", lambda repo: tmp_path / "venv")
    monkeypatch.setattr(rt, "venv_id", lambda v: "5")
    monkeypatch.setattr(
        rt,
        "await_api_budget",
        lambda *a, **k: (_ for _ in ()).throw(rt.ApiBudgetExhausted("exhausted in run_controls")),
    )
    with pytest.raises(rt.ApiBudgetExhausted, match="exhausted in run_controls"):
        rt.run_controls(
            0, {**issue(1), "pr": 10, "base": "b1", "merge": "m1", "commands": ["pytest t.py"]}
        )
    assert rt.load(rt._f("opener", "controls")) == []

    # controls stops with a message and keeps previously recorded control rows.
    cands = [
        {**issue(1), "pr": 10, "base": "b1", "merge": "m1", "commands": ["pytest tests/a.py"]},
        {**issue(2), "pr": 11, "base": "b2", "merge": "m2", "commands": ["pytest tests/b.py"]},
    ]
    rt._f("opener", "cands").parent.mkdir(parents=True, exist_ok=True)
    rt._f("opener", "cands").write_text(json.dumps(cands))

    def fake_control(idx, c):
        if idx == 0:
            row_ok = {"idx": 0, "key": "o/r#1", "usable": True, "why": "ok"}
            rt.append(rt._f("opener", "controls"), row_ok)
            return row_ok
        raise rt.ApiBudgetExhausted("exhausted during controls")

    monkeypatch.setattr(rt, "run_controls", fake_control)
    rc = rt.main(["controls", "--jobs", "1"])
    assert rc != 0
    assert "controls stopped: exhausted during controls" in capsys.readouterr().err
    stored_controls = rt.load(rt._f("opener", "controls"))
    assert [r["key"] for r in stored_controls] == ["o/r#1"]

    # select-stalls saves partial closer stalls without invoking select_attempt_stalls, while
    # preserving previously stored closer and attempt stalls.
    existing = [
        {**issue(9), "kind": "stall", "source": "closer"},
        {**issue(10), "kind": "stall", "source": "attempt"},
    ]
    rt._f("stall", "cands").parent.mkdir(parents=True, exist_ok=True)
    rt._f("stall", "cands").write_text(json.dumps(existing))

    def partial_stalls(rounds, since, why=None):
        raise rt.ApiBudgetExhausted(
            "exhausted during select-stalls",
            partial=[{**issue(12), "kind": "stall", "source": "closer"}],
        )

    monkeypatch.setattr(rt, "select_closer_stalls", partial_stalls)
    monkeypatch.setattr(
        rt,
        "select_attempt_stalls",
        lambda why=None: (_ for _ in ()).throw(
            AssertionError("select_attempt_stalls must not run after budget stop")
        ),
    )
    rc_stalls = rt.main(["select-stalls"])
    assert rc_stalls != 0
    assert "select-stalls stopped: exhausted during select-stalls" in capsys.readouterr().err
    kept_rows = rt.load_json(rt._f("stall", "cands"))
    kept_stalls = {c["issue"]: c["source"] for c in kept_rows}
    assert kept_stalls == {9: "closer", 10: "attempt", 12: "closer"}

    # Real run_arm -> fetch_files -> await_api_budget propagates ApiBudgetExhausted cleanly,
    # stops `run` with a message, records no bogus infra row, and keeps arms already scored.
    run_cands = [
        {**issue(1), "pr": 10, "base": "b1", "merge": "m1", "commands": ["pytest tests/a.py"]},
        {**issue(2), "pr": 11, "base": "b2", "merge": "m2", "commands": ["pytest tests/b.py"]},
    ]
    rt._f("opener", "cands").write_text(json.dumps(run_cands))
    monkeypatch.setattr(
        rt,
        "current_controls",
        lambda *a, **k: {
            "o/r#1": {"key": "o/r#1", "usable": True, "test_files": ["tests/a.py"]},
            "o/r#2": {"key": "o/r#2", "usable": True, "test_files": ["tests/b.py"]},
        },
    )
    monkeypatch.setattr(rt, "environment_status", lambda *a, **k: [])
    monkeypatch.setattr(rt, "brief", lambda *a, **k: "brief")

    real_run_arm = rt.run_arm

    def arm_then_real_exhaust(idx, c, agent, caps, test_files):
        if idx == 0:
            saved = row("o/r#1", agent, list(caps), True)
            rt.append(rt._f("opener", "arms"), saved)
            return saved
        return real_run_arm(idx, c, agent, caps, test_files)

    monkeypatch.setattr(
        rt,
        "await_api_budget",
        lambda *a, **k: (_ for _ in ()).throw(rt.ApiBudgetExhausted("exhausted during run")),
    )
    monkeypatch.setattr(rt, "run_arm", arm_then_real_exhaust)
    rc_run = rt.main(["run", "--baseline-only", "--agents", "cursor", "--jobs", "1"])
    assert rc_run != 0
    assert "run stopped: exhausted during run" in capsys.readouterr().err
    stored_arms = rt.load(rt._f("opener", "arms"))
    assert [r["key"] for r in stored_arms] == ["o/r#1"]
    assert all("infra_error" not in r for r in stored_arms)


def test_a_stop_in_the_second_stall_reader_keeps_the_first_ones_result(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(rt, "DATA", tmp_path / "data")
    stored = {**issue(9), "kind": "stall", "source": "attempt"}
    rt._f("stall", "cands").parent.mkdir(parents=True, exist_ok=True)
    rt._f("stall", "cands").write_text(json.dumps([stored]))
    fresh = {**issue(1), "kind": "stall", "source": "closer"}
    monkeypatch.setattr(rt, "select_closer_stalls", lambda *a, **k: [fresh])

    def stop(why=None):
        raise rt.ApiBudgetExhausted("exhausted in the second reader")

    monkeypatch.setattr(rt, "select_attempt_stalls", stop)
    assert rt.main(["select-stalls"]) == 2
    assert "select-stalls stopped: exhausted in the second reader" in capsys.readouterr().err
    kept = json.loads(rt._f("stall", "cands").read_text())
    assert sorted(c["issue"] for c in kept) == [1, 9]
