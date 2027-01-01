import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

import switch_review


def test_an_issue_closed_during_the_run_does_not_discard_the_measure() -> None:
    data = json.loads((Path(__file__).parent / "fixtures" / "switch_review_fleet.json").read_text())
    now = data["now"]
    repo = "stranske/Orchestrator"
    prs = data["prs"][:2]
    issues = data["issues"]
    issues["2"]["closed_at"] = datetime.fromtimestamp(now + 60, timezone.utc).isoformat()

    def gh(args: list[str]) -> tuple[bool, str, str]:
        target = args[1]
        if target.startswith(f"repos/{repo}/pulls?state=all&"):
            payload = prs
        elif target == "graphql":
            number = next(arg.removeprefix("number=") for arg in args if arg.startswith("number="))
            payload = data["pr_details"][number]
        else:
            assert target.startswith(f"repos/{repo}/issues/"), args
            payload = issues[target.rsplit("/", 1)[1]]
        return True, json.dumps(payload), ""

    row = switch_review._fleet_pr_measures(gh, now, [repo], flow=False)

    assert row["value"] == (
        "median 10 min (1 PR/issue pairs; 1 still open; 0 closed before merge; 0 left out)"
    )

    issues["2"]["closed_at"] = "not-a-timestampZ"
    with pytest.raises(switch_review._FleetReadError, match="would need a valid GitHub timestamp"):
        switch_review._fleet_pr_measures(gh, now, [repo], flow=False)

    del issues["2"]["closed_at"]
    with pytest.raises(switch_review._FleetReadError, match="would need a UTC GitHub timestamp"):
        switch_review._fleet_pr_measures(gh, now, [repo], flow=False)
