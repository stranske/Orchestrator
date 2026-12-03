"""replay_trial: the paired-replay harness. Pure functions only; nothing here launches an agent or reads GitHub."""

import subprocess

import pytest

import replay_trial as rt


@pytest.fixture(autouse=True)
def _no_spawn(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a replay_trial test tried to start a process")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)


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
    adj = rt.holm({"a": 0.01, "b": 0.04, "c": None})
    assert adj == {"a": 0.02, "b": 0.04, "c": None}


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


def test_an_issue_where_only_the_baseline_applies_is_not_planned():
    todo = rt.plan(
        [(0, issue(1))],
        [],
        [("base",), ("base", "x")],
        ["cursor"],
        applicable=lambda c, a: a == ("base",),
    )
    assert todo == []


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
    controls = [
        {"key": "o/r#1", "venv": "2000000000000000000", "usable": True},
        {"key": "o/r#2", "venv": "1000000000000000000", "usable": True},  # another build
        {"key": "o/r#3", "ts": 1.0, "usable": True},  # legacy row, measured before this build
    ]
    assert set(rt.current_controls(controls, cands)) == {"o/r#1"}
    controls.append({"key": "o/r#3", "ts": 3e9, "usable": True})  # re-measured after it
    assert set(rt.current_controls(controls, cands)) == {"o/r#1", "o/r#3"}


def test_pairs_on_issues_without_a_current_usable_control_do_not_count():
    rows = [row("o/r#1", "cursor", [], False), row("o/r#1", "cursor", ["x"], True)]
    rows += [row("o/r#2", "cursor", [], False), row("o/r#2", "cursor", ["x"], True)]
    assert rt.compare(rows, (), ("x",), valid_keys={"o/r#1"})["pairs"] == 1
