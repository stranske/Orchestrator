"""Rail exercise for switch-review: does a held-or-idle switch come back to the owner, and only
when a question can change something?

pass: ORCH_RANGE_LANE_ROLLOUT is ON and range-lane-rollout last fired (non-trial) 8 days ago, past
      REVIEW_DAYS, so it is ON-but-idle and decision-ready; ORCH_STRATEGY_EXPERIMENT is held by a
      recorded decision never revisited, so it is decision-ready; ORCH_EXPLORATION_MODE is held and
      the exploration review reads keep-epsilon, so its criterion is UNMET and it is NOT asked.
break: the same switch fired yesterday, so nothing is idle and the ON-but-idle question vanishes.

Report-only: no --raise, ORCH_SWITCH_REVIEW stays unset, and every input review() takes from the
machine is replaced; each ledger read is logged and must be this fixture. The apply flag is
cleared before import because switch_review reads it then, and a parent that set it would turn
this report-only run into a failing one.
"""

import json
import os
import sys
from pathlib import Path

os.environ.pop("ORCH_SWITCH_REVIEW", None)

import switch_review as m  # noqa: E402

p = Path(__file__).parent
now = 2000000000
ledger = json.loads((p / "ledger.json").read_text())
if sys.argv[1] == "break":
    row = ledger["range-lane-rollout"]
    row["last_invocation"] = now - 86400
    row["event_history"] = [
        {"type": "invocation", "timestamp": now - 86400, "ref": "range_lane.dispatch"}
    ]
calls = []
m.capabilities.load_declared = lambda path: calls.append(str(path)) or ledger
m.stale_runners = lambda: []
m.mirror_drift = lambda: {"status": "ok"}
m.fleet_gates = lambda **_: {"suspect": False}
m._exploration_gate = lambda: {"status": "epsilon_still_preferred", "suspect": False}
m._capability_heartbeat = lambda *a, **k: None
# review() reads the host's weekly firing report directly, not through the loader patch above.
m.firing_regressions = lambda **_: {"status": "unknown", "reason": "fixture", "rows": []}
rep = m.review(
    now=now,
    env={"ORCH_RANGE_LANE_ROLLOUT": "1", "ORCH_VALUE_CHAIN_MONITOR": "0"},
    path=p / "ledger.json",
    feature_goals_fn=lambda _now: {"drifting": [], "errors": []},
)
if not calls or set(calls) != {str(p / "ledger.json")}:
    raise SystemExit("review() did not read this fixture through the patch: %r" % calls)
asked = rep["switch_questions"]["raised"]
not_ready = [r["flag"] for r in rep["switch_questions"]["not_decision_ready"]]
idle = [r["flag"] for r in rep["on_but_idle"]]
ok = (
    idle == ["ORCH_RANGE_LANE_ROLLOUT"]
    and "ORCH_RANGE_LANE_ROLLOUT" in asked
    and "ORCH_STRATEGY_EXPERIMENT" in asked
    and not_ready == ["ORCH_EXPLORATION_MODE"]
    and rep["switch_questions"]["apply_enabled"] is False
)
print(
    json.dumps(
        {
            "status": "PASS" if ok else "FAIL",
            "on_but_idle": idle,
            "asked": asked,
            "not_decision_ready": not_ready,
            "loader_calls": len(calls),
        },
        indent=2,
    )
)
