"""instrument_findings: observer findings -> agent issues -> acted_on / outcome for the monitor."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import instrument_findings as f  # noqa: E402

NOW = 1_797_200_000
DAY = 86400


def _iso(ts: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGH:
    """A tiny in-memory issue tracker speaking the `gh api` argv shapes the module uses."""

    def __init__(self) -> None:
        self.issues: dict[int, dict] = {}
        self.timelines: dict[int, list[dict]] = {}
        self.calls: list[list[str]] = []
        self.next = 100
        self.fail_list = False

    def __call__(self, args: list[str]) -> tuple[bool, str, str]:
        self.calls.append(args)
        endpoint = next(a for a in args[1:] if a.startswith("repos/"))
        fields = {}
        labels = []
        for i, a in enumerate(args):
            if a == "-f":
                k, _, v = args[i + 1].partition("=")
                if k == "labels[]":
                    labels.append(v)
                else:
                    fields[k] = v
        method = args[args.index("-X") + 1] if "-X" in args else "GET"
        if "/labels/" in endpoint and method == "GET":
            return True, "{}", ""
        if endpoint.startswith(f"repos/{f.REPO}/issues?"):
            if self.fail_list:
                return False, "", "unmeasured: boom"
            return True, json.dumps([list(self.issues.values())]), ""
        if endpoint == f"repos/{f.REPO}/issues" and method == "POST":
            n = self.next
            self.next += 1
            self.issues[n] = {
                "number": n,
                "state": "open",
                "state_reason": None,
                "body": fields["body"],
                "title": fields["title"],
                "labels": [{"name": x} for x in labels],
                "created_at": _iso(NOW),
            }
            return True, json.dumps({"number": n}), ""
        if "/timeline" in endpoint:
            n = int(endpoint.split("/issues/")[1].split("/")[0])
            return True, json.dumps([self.timelines.get(n, [])]), ""
        if "/comments" in endpoint:
            return True, "{}", ""
        if method == "PATCH":
            n = int(endpoint.rsplit("/", 1)[1])
            self.issues[n]["state"] = fields["state"]
            self.issues[n]["state_reason"] = fields.get("state_reason")
            return True, "{}", ""
        return True, "{}", ""

    def writes(self) -> list[list[str]]:
        return [c for c in self.calls if "-X" in c]


def _firing(tmp: Path, *, ts: int = NOW, regressed=("adversarial-review",), retired=None) -> None:
    artifact = {
        "generated_at": ts,
        "ledger_measurement": "measured",
        "regressed": [
            {"capability_id": c, "tolerance_days": 7.0, "unchanged_for_days": 7.0}
            for c in regressed
        ],
        "never_fired": [],
        "retired_but_invoked": [
            {"capability_id": c, "invocations": [{"timestamp": ts - 5, "type": "invocation"}]}
            for c in (retired or [])
        ],
        "retired_but_invoked_measurement": "measured",
    }
    (tmp / f.ARTIFACTS[f.FIRING]).write_text(json.dumps(artifact))


def _activation(tmp: Path, rows: list[dict], *, ts: int = NOW) -> None:
    (tmp / f.ARTIFACTS[f.ACTIVATION]).write_text(json.dumps({"generated_at": ts, "rows": rows}))


ENV = {f.KILL_SWITCH: "1"}


def test_activation_findings_are_the_audited_unreachable_rows_only():
    rows = [
        {
            "capability_id": "a",
            "audited": True,
            "reachable": False,
            "defects": ["no_heartbeat", "entrypoint_no_caller"],
        },
        {
            "capability_id": "b",
            "audited": True,
            "reachable": True,
            "defects": ["advisor_reach_regression"],
        },
        {"capability_id": "c", "audited": False, "reachable": False, "defects": ["no_heartbeat"]},
        {"capability_id": "d", "audited": True, "reachable": False, "defects": []},
    ]
    got = sorted((x["capability_id"], x["kind"]) for x in f.activation_findings({"rows": rows}))
    assert got == [("a", "entrypoint_no_caller"), ("a", "no_heartbeat"), ("d", "unreachable")]


def test_firing_findings_take_the_persisted_kinds_and_never_overdue_alone():
    art = {
        "regressed": [{"capability_id": "x", "tolerance_days": 2.0}],
        "never_fired": ["y"],
        "overdue": [{"capability_id": "z", "silent_days": 0.3}],
        "retired_but_invoked": [
            {"capability_id": "r", "invocations": [{"timestamp": 5}, {"timestamp": 9}]}
        ],
    }
    got = {(x["capability_id"], x["kind"]): x["detail"] for x in f.firing_findings(art)}
    assert set(got) == {("x", "regressed"), ("y", "never_fired"), ("r", "retired_but_invoked")}
    assert got[("r", "retired_but_invoked")] == {"invocation_count": 2, "last_invocation": 9}


def test_a_finding_becomes_one_labelled_issue_and_a_second_run_does_not_duplicate(tmp_path):
    _firing(tmp_path)
    gh = FakeGH()
    first = f.reconcile(f.FIRING, gh=gh, now=NOW, state_dir=tmp_path, env=ENV)
    assert (first["findings"], first["created"], first["open"]) == (1, 1, 1)
    (issue,) = gh.issues.values()
    assert {lbl["name"] for lbl in issue["labels"]} == {f.LABEL, f.PRIORITY_LABEL}
    assert f.marker(f.FIRING, "adversarial-review", "regressed") in issue["body"]
    for heading in ("## Why", "## Tasks", "## Acceptance Criteria", "## Non-Goals"):
        assert heading in issue["body"]
    second = f.reconcile(f.FIRING, gh=gh, now=NOW + 60, state_dir=tmp_path, env=ENV)
    assert second["created"] == 0 and len(gh.issues) == 1


def test_a_cleared_finding_closes_its_issue_and_a_recurrence_reopens_it(tmp_path):
    _firing(tmp_path)
    gh = FakeGH()
    f.reconcile(f.FIRING, gh=gh, now=NOW, state_dir=tmp_path, env=ENV)
    _firing(tmp_path, ts=NOW + DAY, regressed=())
    cleared = f.reconcile(f.FIRING, gh=gh, now=NOW + DAY, state_dir=tmp_path, env=ENV)
    # The drained state is a reachable, printed state: findings 0, open 0, closed 1.
    assert (cleared["findings"], cleared["open"], cleared["closed"]) == (0, 0, 1)
    (issue,) = gh.issues.values()
    assert (issue["state"], issue["state_reason"]) == ("closed", "completed")
    _firing(tmp_path, ts=NOW + 2 * DAY)
    again = f.reconcile(f.FIRING, gh=gh, now=NOW + 2 * DAY, state_dir=tmp_path, env=ENV)
    assert again["reopened"] == 1 and issue["state"] == "open"
    rec = f.load_record(tmp_path)["findings"][f.key(f.FIRING, "adversarial-review", "regressed")]
    assert rec["cleared_ts"] is None and rec["recurrences"] == 1


def test_an_issue_closed_as_not_planned_is_left_closed(tmp_path):
    _firing(tmp_path)
    gh = FakeGH()
    f.reconcile(f.FIRING, gh=gh, now=NOW, state_dir=tmp_path, env=ENV)
    (issue,) = gh.issues.values()
    issue.update(state="closed", state_reason="not_planned")
    out = f.reconcile(f.FIRING, gh=gh, now=NOW + 60, state_dir=tmp_path, env=ENV)
    assert out["left_not_planned"] == 1 and issue["state"] == "closed"


@pytest.mark.parametrize(
    "setup, reason",
    [
        (lambda tmp: _firing(tmp, ts=NOW - 3 * DAY), "d old"),
        (lambda tmp: None, "unread"),
    ],
)
def test_an_unread_or_stale_artifact_clears_nothing(tmp_path, setup, reason):
    _firing(tmp_path)
    gh = FakeGH()
    f.reconcile(f.FIRING, gh=gh, now=NOW - 4 * DAY, state_dir=tmp_path, env=ENV)
    (tmp_path / f.ARTIFACTS[f.FIRING]).unlink()
    setup(tmp_path)
    before = f.record_path(tmp_path).read_text()
    calls = len(gh.calls)
    out = f.reconcile(f.FIRING, gh=gh, now=NOW, state_dir=tmp_path, env=ENV)
    assert reason in out["skipped"]
    assert len(gh.calls) == calls and f.record_path(tmp_path).read_text() == before


def test_an_unmeasured_retired_kind_keeps_its_issue_open(tmp_path):
    _firing(tmp_path, regressed=(), retired=["capability-propensity"])
    gh = FakeGH()
    f.reconcile(f.FIRING, gh=gh, now=NOW, state_dir=tmp_path, env=ENV)
    art = json.loads((tmp_path / f.ARTIFACTS[f.FIRING]).read_text())
    art.update(retired_but_invoked=[], retired_but_invoked_measurement="unmeasured: ledger unread")
    (tmp_path / f.ARTIFACTS[f.FIRING]).write_text(json.dumps(art))
    out = f.reconcile(f.FIRING, gh=gh, now=NOW + 60, state_dir=tmp_path, env=ENV)
    assert out["closed"] == 0 and out["open"] == 1


def test_the_kill_switch_writes_nothing(tmp_path):
    _firing(tmp_path)
    gh = FakeGH()
    out = f.reconcile(f.FIRING, gh=gh, now=NOW, state_dir=tmp_path, env={f.KILL_SWITCH: "0"})
    assert out["skipped"] == f"{f.KILL_SWITCH}=0" and not gh.calls
    assert not f.record_path(tmp_path).exists()


def test_an_unreadable_issue_list_changes_nothing(tmp_path):
    _firing(tmp_path)
    gh = FakeGH()
    gh.fail_list = True
    out = f.reconcile(f.FIRING, gh=gh, now=NOW, state_dir=tmp_path, env=ENV)
    assert out["skipped"] == "issue list unread" and not gh.writes()


def _pr(n: int, merged: int | None) -> dict:
    return {
        "event": "cross-referenced",
        "source": {
            "issue": {
                "number": n,
                "repository": {"full_name": f.REPO},
                "pull_request": {"merged_at": _iso(merged) if merged else None},
            }
        },
    }


def test_the_chain_counts_a_merged_referencing_pr_as_the_act_and_the_clear_as_its_outcome(tmp_path):
    _firing(tmp_path, regressed=("a", "b", "c"))
    gh = FakeGH()
    f.reconcile(f.FIRING, gh=gh, now=NOW, state_dir=tmp_path, env=ENV)
    numbers = {i["body"].split(":")[2]: n for n, i in gh.issues.items()}
    gh.timelines[numbers["a"]] = [_pr(900, NOW + 3600), _pr(901, None)]  # merged act; open PR
    gh.timelines[numbers["b"]] = [_pr(902, NOW + 3600)]
    # c: cleared with no referencing PR. a and c clear; b is still reported.
    _firing(tmp_path, ts=NOW + DAY, regressed=("b",))
    f.reconcile(f.FIRING, gh=gh, now=NOW + DAY, state_dir=tmp_path, env=ENV)
    got = f.chain(f.load_record(tmp_path), f.FIRING, NOW + DAY)
    assert got == {
        "findings": 3,
        "acted_on": 2,
        "outcome": 1,
        "outcome_success": 1,
        "outcome_open": 1,
        "cleared_unattributed": 1,
    }


def test_a_pr_merged_before_the_issue_opened_is_not_an_act(tmp_path):
    """Deliberate break -> revert: dropping the `merged >= opened` filter in `chain` (or the
    `since` filter in `merged_prs`) makes this count 1 and fails here."""
    _firing(tmp_path)
    gh = FakeGH()
    f.reconcile(f.FIRING, gh=gh, now=NOW, state_dir=tmp_path, env=ENV)
    (n,) = gh.issues
    gh.timelines[n] = [_pr(800, NOW - DAY)]
    f.reconcile(f.FIRING, gh=gh, now=NOW + 60, state_dir=tmp_path, env=ENV)
    assert f.chain(f.load_record(tmp_path), f.FIRING, NOW + 60)["acted_on"] == 0
    rec = next(iter(f.load_record(tmp_path)["findings"].values()))
    rec["merged_prs"] = [{"pr": "x#1", "merged_at": NOW - DAY}]
    assert f.chain({"findings": {"k": rec}}, f.FIRING, NOW + 60)["acted_on"] == 0


def test_the_drained_status_line_prints(tmp_path):
    lines = f.status_lines({"findings": {}, "runs": {}}, NOW)
    assert lines[0].startswith(f"{f.ACTIVATION}: never reconciled; in 30 d: findings 0, acted on 0")
    assert f.status_lines(None, NOW) == [f"instrument findings: {f.RECORD_NAME} unreadable"]


def test_the_monitor_reads_the_chain_for_both_observers(tmp_path):
    import value_chain_monitor as vcm

    _activation(
        tmp_path,
        [{"capability_id": "z", "audited": True, "reachable": False, "defects": ["no_heartbeat"]}],
    )
    (tmp_path / "capability-activation.json").write_text(
        json.dumps(
            {**json.loads((tmp_path / "capability-activation.json").read_text()), "total": 44}
        )
    )
    _firing(tmp_path)
    art = json.loads((tmp_path / f.ARTIFACTS[f.FIRING]).read_text())
    art.update(total=40, fired_ever=40, never_fired=[])
    (tmp_path / f.ARTIFACTS[f.FIRING]).write_text(json.dumps(art))
    # Before any reconcile there is no record: the generic counts stand (no chain).
    out = vcm._observer_usable(NOW, tmp_path)
    assert all("situation_chain" not in out[c] for c in vcm.OBSERVER_ARTIFACTS)
    gh = FakeGH()
    f.reconcile(f.FIRING, gh=gh, now=NOW, state_dir=tmp_path, env=ENV)
    (n,) = gh.issues
    gh.timelines[n] = [_pr(950, NOW + 60)]
    f.reconcile(f.FIRING, gh=gh, now=NOW + 120, state_dir=tmp_path, env=ENV)
    out = vcm._observer_usable(NOW + 120, tmp_path)
    firing = out[f.FIRING]["situation_chain"]
    assert (firing["acted_on"], firing["outcome"], firing["outcome_open"]) == (1, 0, 1)
    assert out[f.ACTIVATION]["situation_chain"]["acted_on"] == 0
    # One unit per step: demand and usable are both findings, never rows judged against runs.
    steps = ("demand", "invocation_count", "usable")
    assert [out[f.FIRING][step] for step in steps] == [1, 1, 1]
    # An unreadable record is unmeasured, never zero.
    f.record_path(tmp_path).write_text("{not json")
    out = vcm._observer_usable(NOW + 120, tmp_path)
    assert out[f.FIRING]["situation_chain"]["acted_on"] is None
