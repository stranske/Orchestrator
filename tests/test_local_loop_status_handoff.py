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
