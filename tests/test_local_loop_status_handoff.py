"""local_loop status must report real GitHub outcomes after hand-off removes the loop label (#1976)."""

from __future__ import annotations

import json

import local_loop as ll


class StatusGH:
    """Fake GitHub reader: label search plus optional direct PR outcomes."""

    def __init__(self, *, direct: dict[str, str | None], merged_nodes=None, closed_nodes=None):
        self.direct = direct
        self._merged = merged_nodes or []
        self._closed = closed_nodes or []

    def merged_prs(self):
        return self._merged

    def closed_unmerged_prs(self):
        return self._closed

    def pr_outcomes_for_targets(self, targets: list[str]) -> dict[str, str | None]:
        return {t: self.direct.get(t) for t in targets}


def test_handed_off_merged_pr_is_reported_merged(tmp_path, monkeypatch):
    monkeypatch.setattr(ll, "STATE_DIR", tmp_path)
    target = "o/r#99"
    tmp_path.joinpath(ll.state_path(target).name).write_text(
        json.dumps(
            {
                "target": target,
                "status": "handed-off",
                "rounds": [{"started": 1}, {"started": 2}],
            }
        )
    )
    # label search omits the handed-off PR; direct read says merged
    gh = StatusGH(direct={target: "merged"})
    row = next(r for r in ll.status(gh)["prs"] if r["target"] == target)
    assert row["outcome"] == "merged"
    assert row["merged"] is True


def test_unreadable_pr_is_unknown_not_open(tmp_path, monkeypatch):
    monkeypatch.setattr(ll, "STATE_DIR", tmp_path)
    target = "o/r#100"
    tmp_path.joinpath(ll.state_path(target).name).write_text(
        json.dumps({"target": target, "status": "handed-off", "rounds": [{}]})
    )
    gh = StatusGH(direct={target: None})
    res = ll.status(gh)
    row = next(r for r in res["prs"] if r["target"] == target)
    assert row["outcome"] == "unknown"
    assert "unknown 1" in res["pass_a_line"]
    assert "open" not in res["pass_a_line"].split("unknown", 1)[1]


def test_pr_outcomes_for_targets_parses_batch(monkeypatch):
    calls: list[str] = []

    def fake_gh(args, **_kw):
        calls.append(" ".join(args))
        return json.dumps(
            {
                "data": {
                    "repository": {
                        "p1": {"number": 1, "state": "MERGED", "mergedAt": "2026-01-01T00:00:00Z"},
                        "p2": {"number": 2, "state": "CLOSED", "mergedAt": None},
                        "p3": {"number": 3, "state": "OPEN", "mergedAt": None},
                        "p4": None,
                    }
                }
            }
        )

    monkeypatch.setattr(ll, "_gh", fake_gh)
    out = ll.GitHub().pr_outcomes_for_targets(["o/r#1", "o/r#2", "o/r#3", "o/r#4", "o/r#x"])
    assert out["o/r#1"] == "merged"
    assert out["o/r#2"] == "closed unmerged"
    assert out["o/r#3"] == "open"
    assert out["o/r#4"] is None  # missing node (no per-PR fallback succeeds on the same payload)
    assert out["o/r#x"] is None  # malformed target never reaches GitHub


def test_pr_outcomes_for_targets_falls_back_per_pr_on_batch_error(monkeypatch):
    def fake_gh(args, **_kw):
        query = next(a for a in args if a.startswith("query="))
        if query.count("pullRequest(") > 1:  # the batch errors; single-PR reads succeed
            return json.dumps({"errors": [{"message": "NOT_FOUND"}], "data": None})
        number = int(query.split("pullRequest(number:")[1].split(")")[0])
        state = {5: "MERGED", 6: "OPEN"}[number]
        return json.dumps(
            {"data": {"repository": {f"p{number}": {"number": number, "state": state}}}}
        )

    monkeypatch.setattr(ll, "_gh", fake_gh)
    out = ll.GitHub().pr_outcomes_for_targets(["o/r#5", "o/r#6"])
    assert out == {"o/r#5": "merged", "o/r#6": "open"}
