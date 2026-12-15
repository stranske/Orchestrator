"""replay_trial pre-merge sweep (owner decision 2026-12-15): named commands at the PR head that merged,
a clean failure confirmed against the repo's tip. No processes, no GitHub, no agents."""

import subprocess
from pathlib import Path

import pytest

import replay_trial as rt


@pytest.fixture(autouse=True)
def _sandbox(monkeypatch, tmp_path):
    def refuse(*a, **k):
        raise AssertionError("a premerge sweep test tried to start a process")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(rt, "DATA", tmp_path)
    monkeypatch.setattr(rt, "spend_api_call", lambda *a, **k: 1)
    monkeypatch.setattr(rt, "venv_id", lambda v: "venv-1")


def cand(n=1, head="h" * 40, commands=("python3 -m pytest -p no:cov tests/test_a.py",)):
    return {
        "kind": "premerge",
        "repo": "o/r",
        "issue": n,
        "pr": 100 + n,
        "head": head,
        "commands": list(commands),
    }


def at(*rcs):
    nodes = {f"cmd{i}": {"rc": rc, "tail": f"tail {rc}"} for i, rc in enumerate(rcs)}
    return {"pass": all(rc == 0 for rc in rcs), "scorer_error": 3 in rcs, "nodes": nodes}


def control(c, head_rcs, tip_rcs=None, boom=None):
    """run_premerge_control with fake clones: the head answers head_rcs, the tip answers tip_rcs."""
    seen = []

    def provision_fn(repo, sha, dest):
        if boom:
            raise boom
        seen.append(sha)
        return Path(dest)

    def score_fn(tree, commands, v):
        return at(*(head_rcs if tree.name == "head" else tip_rcs))

    row = rt.run_premerge_control(
        0,
        c,
        tip_of=lambda repo: "t" * 40,
        score_fn=score_fn,
        provision_fn=provision_fn,
        venv_fn=lambda repo: Path("/v"),
    )
    return row, seen


@pytest.mark.parametrize(
    "rcs, cls",
    [
        ((0, 0), "pass"),
        ((1, 0), "fail"),
        ((4,), "node_absent"),
        ((5, 0), "node_absent"),
        ((2,), "collection_error"),
        ((1, 4), "fail"),  # one assertion failure is enough to be a failure
        ((3,), "unrunnable"),
        (("timeout", 1), "timeout"),
    ],
)
def test_premerge_class(rcs, cls):
    assert rt.premerge_class(at(*rcs)) == cls


def test_a_head_that_fails_and_the_tip_passes_is_a_real_failure():
    row, seen = control(cand(), (1,), (0,))
    assert row["class"] == "real_failure"
    assert seen == ["h" * 40, "t" * 40]  # the exact head that merged, then the repo's tip
    assert row["tip"] == "t" * 40 and row["head_nodes"]["cmd0"]["rc"] == 1
    assert rt.load(rt._f("premerge", "controls")) == [row]


def test_a_failure_the_tip_also_fails_is_not_counted_real():
    row, _ = control(cand(), (1,), (1,))
    assert row["class"] == "fails_at_tip_too"


def test_a_passing_head_never_reads_the_tip():
    row, seen = control(cand(), (0,))
    assert row["class"] == "pass" and seen == ["h" * 40] and "tip" not in row


def test_an_absent_node_is_its_own_class_and_reads_no_tip():
    row, seen = control(cand(), (4,))
    assert row["class"] == "node_absent" and seen == ["h" * 40]


def test_a_clone_that_cannot_reach_github_is_a_free_infra_row():
    row, _ = control(cand(), (0,), boom=rt.TransportError("Could not resolve host: github.com"))
    assert row["class"] == "infra" and row["transport"] is True


def test_todo_retries_infra_until_max_attempts_and_skips_transport():
    c = cand()
    infra = {"key": "o/r#1", "class": "infra", "fp": rt.premerge_fp(c)}
    assert rt.premerge_todo([], [c]) == [(0, c)]
    assert rt.premerge_todo([{**infra, "transport": True}] * 5, [c]) == [(0, c)]
    assert rt.premerge_todo([infra] * (rt.MAX_ATTEMPTS - 1), [c]) == [(0, c)]
    assert rt.premerge_todo([infra] * rt.MAX_ATTEMPTS, [c]) == []
    assert rt.premerge_todo([{**infra, "class": "pass"}], [c]) == []


def test_a_reselected_head_needs_a_new_row():
    old = cand()
    row = {"key": "o/r#1", "class": "pass", "fp": rt.premerge_fp(old)}
    assert rt.premerge_todo([row], [cand(head="g" * 40)]) == [(0, cand(head="g" * 40))]


def test_report_counts_real_of_runnable_and_says_when_the_sweep_is_complete():
    cands = [cand(n) for n in range(1, 5)]

    def r(n, cls):
        return {
            "key": f"o/r#{n}",
            "class": cls,
            "fp": rt.premerge_fp(cand(n)),
            "pr": 100 + n,
            "head": "h" * 40,
        }

    rows = [r(1, "real_failure"), r(2, "pass"), r(3, "node_absent")]
    lines = rt.premerge_report(rows, cands)
    assert lines[0].startswith("premerge sweep: real failing merge heads 1 of 2 runnable (50.0%)")
    assert "1 of 4 candidates still to control" in lines[0]
    assert "short by 19" in lines[0] and "(final)" not in lines[0]
    assert "  real failure: o/r#1 PR #101 head hhhhhhhhhhhh" in lines
    done = rt.premerge_report(rows + [r(4, "fails_at_tip_too")], cands)[0]
    assert "complete" in done and "short by 19 (final)" in done


def test_a_fully_drained_sweep_with_no_real_failure_prints_zero_not_unmeasured():
    """Latched-gate Q4: 'measured zero' and 'nothing runnable' must print differently."""
    c = cand()
    zero = rt.premerge_report([{"key": "o/r#1", "class": "pass", "fp": rt.premerge_fp(c)}], [c])[0]
    assert "0 of 1 runnable (0.0%)" in zero and "complete" in zero
    none = rt.premerge_report(
        [{"key": "o/r#1", "class": "node_absent", "fp": rt.premerge_fp(c)}], [c]
    )[0]
    assert "0 of 0 runnable (unmeasured (no runnable head))" in none


def test_select_premerge_keeps_untouched_tests_and_the_head(monkeypatch):
    import json

    class R:
        def __init__(self, out):
            self.stdout = out

    body = "## Acceptance\n- `python3 -m pytest -p no:cov tests/test_a.py` passes"
    issues = json.dumps({"n": 7, "t": "T", "b": body, "c": "2026-11-01T00:00:00Z"})
    gql = {
        "data": {
            "repository": {
                "issue": {
                    "closedByPullRequestsReferences": {
                        "nodes": [
                            {
                                "number": 70,
                                "merged": True,
                                "headRefOid": "e" * 40,
                                "mergeCommit": {
                                    "oid": "m" * 40,
                                    "parents": {"nodes": [{"oid": "b" * 40}]},
                                },
                                "files": {"nodes": [{"path": "src/x.py"}]},
                            }
                        ]
                    }
                }
            }
        }
    }
    monkeypatch.setattr(
        rt, "sh", lambda argv, **k: R(issues if "--paginate" in argv else json.dumps(gql))
    )
    import lane_hooks

    monkeypatch.setattr(
        lane_hooks, "_issue_commands", lambda t: ["python3 -m pytest -p no:cov tests/test_a.py"]
    )
    got = rt.select(["o/r"], "2026-10-01T00:00:00Z", premerge=True)
    assert [(g["kind"], g["head"], g["pr"], g["tests_touched"]) for g in got] == [
        ("premerge", "e" * 40, 70, False)
    ]
    assert (
        rt.select(["o/r"], "2026-10-01T00:00:00Z") == []
    )  # the opener kind still needs touched tests
