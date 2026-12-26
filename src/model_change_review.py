#!/usr/bin/env python3
"""After an agent's main model changes, compare its real pass rate with the model it replaced.

WHY (owner decision 2026-12-23, "Compare on live work"). `local-model-profile-trial` was built to say
whether a new model is worth its place, by running a lab task on each candidate. It never produced a
trial in 120 days, while the lanes ran every new main model on hundreds of rated issues a month. The
comparison is therefore read from that work.

WHAT IT READS. The Brain's live (non-experiment, non-offload) implement runs whose model is recorded
(the hosted keepalive runs carry none, and adapter placeholders such as `:default` name none), rated
PASS or FAIL, without the failure classes no learner scores
(`feedback.LEARNING_EXCLUDED_FAILURE_CLASSES`), and at least SETTLE_S old, because successes are
recorded sooner than failures.

- A CHANGE is the first rated run from which SUSTAIN_SHARE of an agent's next SUSTAIN_RUNS rated
  runs use a model other than its current main one. It is read from the runs, so no table edit has
  to be reported.
- BEFORE is the replaced model's last BEFORE_MAX rated runs; one replaced before it had BEFORE_MIN is
  topped up to that from the main models before it. AFTER is the new model's first AFTER_RUNS.
- THE SAME WEEKS are allowed for: other agents that ran one unchanged model through both periods give
  the change that everyone saw (issue mix, CI, how runs are rated), and it is subtracted. Where no
  other agent did, a fall cannot be told from a harder month and there is no verdict (`no_control`).
- A CLEAR DROP is an adjusted change below zero at one-sided p < ALPHA. Each change is read once, when
  AFTER reaches AFTER_RUNS; the verdict is stored and never re-read.

Nothing switches by itself. A clear drop becomes one issue (`instrument_findings`), which closes when
the agent's main model changes again or a decision that cites the comparison is recorded (`cite`).

THE CAPABILITY'S OWN TEST (stop 2027-06-30): each of the next NEXT_CHANGES changes after TEST_FROM gets
a verdict, and at least one is cited in a model decision; otherwise the row retires.

Nearest: model_profile_trial_bridge.py - that one carries a lab task to a candidate model under
quarantine; this one runs nothing and compares the ordinary work each main model already did.

    python3 model_change_review.py                 # read only
    python3 model_change_review.py --write         # the weekly review's write (the deployed tick)
    python3 model_change_review.py cite --agent codex --model gpt-6.2-sol --decision <url or path>
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import capabilities
import feedback

CAPABILITY_ID = "local-model-profile-trial"
ARTIFACT = "model-change-review.json"
# AFTER_RUNS and the BEFORE range set how small a drop shows. Measured on codex's change of 2026-11-19
# with the control's own noise included: 110 a side finds a 15-point drop 60% of the time; these 84%.
AFTER_RUNS = 160
BEFORE_MIN = 110
BEFORE_MAX = 320
ALPHA = 0.05
SETTLE_S = 7 * 86400
SUSTAIN_RUNS = 20
SUSTAIN_SHARE = 0.7
LOOKBACK_S = 180 * 86400
MIN_CONTROL = 30  # rated runs a period needs before another agent says anything about those weeks
NEXT_CHANGES = 3
TEST_FROM = 1798243200  # 2026-12-26T00:00Z
STOP = "2027-06-30"
# An adapter's own tag (`codex:full:default`, `vibe:default`, `agy:default`) names no model.
_TAG = re.compile(r"^[a-z]+:(?!.*:)", re.IGNORECASE)


def _is_placeholder(value: str) -> bool:
    cleaned = value.strip()
    if not cleaned or cleaned.startswith(("<", "[")):
        return True
    return cleaned.strip("<>[](){}").strip().lower() in feedback.MODEL_PLACEHOLDERS


def model_name(raw: Any) -> str | None:
    text = str(raw or "").strip()
    if not text or text.count(":") >= 2 or text.startswith(":"):
        return None
    if ":" in text and _is_placeholder(text.split(":", 1)[1]):
        return None
    name = _TAG.sub("", text).strip()
    if _is_placeholder(name):
        return None
    return name


def state_path() -> Path:
    state = os.environ.get("ORCH_STATE_DIR", str(Path.home() / ".codex" / "orchestrator"))
    return Path(state) / ARTIFACT


def load_state(path: Path | None = None) -> dict:
    """The stored verdicts and citations. A missing file is an empty record; a damaged one raises,
    because writing over it would lose verdicts that are read only once."""
    p = path or state_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{p} is not an object")
    return data


def _save(data: Mapping, path: Path | None = None) -> None:
    p = path or state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=f".{ARTIFACT}.")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
    os.replace(tmp, p)


def read_runs(db: Path | None = None, *, now: int) -> list[dict]:
    """Live implement runs with a recorded model, oldest first. `ok` is None while a run is unrated."""
    path = Path(db or feedback.DB_PATH)
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)) as con:
        rows = con.execute(
            "SELECT r.agent, r.model, r.ts, o.adjudicated_verdict, o.failure_class FROM runs r "
            "LEFT JOIN outcomes o ON o.run_id = r.run_id WHERE r.task_type = 'implement' "
            "AND TRIM(COALESCE(r.experiment_id, '')) = '' "
            "AND LOWER(TRIM(COALESCE(r.mode, ''))) != 'offload' "
            "AND LOWER(TRIM(COALESCE(r.run_id, ''))) NOT LIKE 'offload:%' "
            "AND r.model IS NOT NULL AND r.ts BETWEEN ? AND ? ORDER BY r.ts, r.run_id",
            (now - LOOKBACK_S, now),
        ).fetchall()
    out = []
    for agent, raw, ts, verdict, failure in rows:
        model = model_name(raw)
        if model is None:
            continue
        rated = verdict in ("PASS", "FAIL") and (
            failure not in feedback.LEARNING_EXCLUDED_FAILURE_CLASSES
        )
        ok = (verdict == "PASS") if rated and ts <= now - SETTLE_S else None
        out.append({"agent": agent, "model": model, "ts": int(ts), "ok": ok})
    return out


def main_models(runs: Sequence[Mapping]) -> list[dict]:
    """One agent's main models in order: [{"model", "since"}], read from rated runs only."""
    rated = [r for r in runs if r.get("ok", True) is not None]
    held: list[dict] = []
    for i, run in enumerate(rated):
        current = held[-1]["model"] if held else None
        window = rated[i : i + SUSTAIN_RUNS]
        if run["model"] == current or len(window) < SUSTAIN_RUNS:
            continue
        if sum(r["model"] == run["model"] for r in window) >= SUSTAIN_SHARE * SUSTAIN_RUNS:
            held.append({"model": run["model"], "since": run["ts"]})
    return held


def _tally(runs: Sequence[Mapping]) -> tuple[int, int]:
    return sum(1 for r in runs if r["ok"]), len(runs)


def _var(success: int, n: int) -> float:
    p = (success + 1) / (n + 2)  # never zero at 0% or 100%
    return p * (1 - p) / n


def control_change(
    by_agent: Mapping[str, Sequence[Mapping]], agent: str, before: tuple, after: tuple
) -> dict | None:
    """The change other agents saw between the two periods, each on ONE model it used in both."""
    parts = []
    for other, runs in sorted(by_agent.items()):
        if other == agent:
            continue
        for model in sorted({r["model"] for r in runs}):
            rated = [r for r in runs if r["model"] == model and r["ok"] is not None]
            b = _tally([r for r in rated if before[0] <= r["ts"] <= before[1]])
            a = _tally([r for r in rated if after[0] <= r["ts"] <= after[1]])
            if min(a[1], b[1]) >= MIN_CONTROL:
                parts.append((a[0] / a[1] - b[0] / b[1], _var(*a) + _var(*b), f"{other} {model}"))
    if not parts:
        return None
    total = sum(1 / v for _, v, _ in parts)
    return {
        "change": sum(d / v for d, v, _ in parts) / total,
        "var": 1 / total,
        "agents": [name for _, _, name in parts],
    }


def compare(by_agent: Mapping[str, Sequence[Mapping]], agent: str, held: list, i: int) -> dict:
    """The comparison for the change to `held[i]`: a verdict, or what it still waits for."""
    runs, new = by_agent[agent], held[i]
    until = held[i + 1]["since"] if i + 1 < len(held) else None
    earlier = {h["model"] for h in held[:i]} - {new["model"]}
    after = [
        r
        for r in runs
        if r["model"] == new["model"]
        and r["ok"] is not None
        and r["ts"] >= new["since"]
        and (until is None or r["ts"] < until)
    ][:AFTER_RUNS]
    past = [r for r in runs if r["ok"] is not None and r["ts"] < new["since"]]
    before = [r for r in past if r["model"] == held[i - 1]["model"]][-BEFORE_MAX:]
    if len(before) < BEFORE_MIN:
        before = [r for r in past if r["model"] in earlier][-BEFORE_MIN:]
    out: dict[str, Any] = {
        "agent": agent,
        "model": new["model"],
        "since": new["since"],
        "previous": sorted({r["model"] for r in before}),
        "before": list(_tally(before)),
        "after": list(_tally(after)),
    }
    if len(before) < BEFORE_MIN:
        return {**out, "state": "no_baseline"}
    if len(after) < AFTER_RUNS:
        return {**out, "state": "waiting" if until is None else "replaced_first"}
    control = control_change(
        by_agent,
        agent,
        (before[0]["ts"], before[-1]["ts"]),
        (after[0]["ts"], after[-1]["ts"]),
    )
    if control is None:
        return {**out, "state": "no_control"}
    (b, nb), (a, na) = _tally(before), _tally(after)
    raw = a / na - b / nb
    change = raw - control["change"]
    se = math.sqrt(_var(a, na) + _var(b, nb) + control["var"])
    p = 0.5 * math.erfc(-(change / se) / math.sqrt(2))
    return {
        **out,
        "state": "clear_drop" if p < ALPHA else "no_clear_drop",
        "raw_change": raw,
        "others_change": control["change"],
        "others": control["agents"],
        "change": change,
        "p": p,
    }


DECIDED = ("clear_drop", "no_clear_drop")
NO_VERDICT = ("no_baseline", "replaced_first", "no_control")


def _key(row: Mapping) -> str:
    return f"{row['agent']}:{row['model']}:{row['since']}"


def review(*, now: int | None = None, db: Path | None = None, state: Mapping | None = None) -> dict:
    """Every change in the lookback, with stored verdicts kept as they were first read."""
    now = int(time.time()) if now is None else now
    stored = dict(load_state() if state is None else state)
    by_agent: dict[str, list[dict]] = {}
    for run in read_runs(db, now=now):
        by_agent.setdefault(run["agent"], []).append(run)
    decided = {_key(r): r for r in stored.get("changes") or [] if r.get("state") in DECIDED}
    changes, current = [], {}
    for agent, runs in sorted(by_agent.items()):
        held = main_models(runs)
        if held:
            current[agent] = held[-1]["model"]
        for i in range(1, len(held)):
            row = compare(by_agent, agent, held, i)
            changes.append(decided.pop(_key(row), None) or {**row, "read_at": now})
    changes += decided.values()  # older than the lookback: still a verdict
    changes.sort(key=lambda r: (r["since"], r["agent"]))
    return {
        "generated_at": now,
        "changes": changes,
        "current": current,
        "citations": list(stored.get("citations") or []),
    }


def cited(row: Mapping, citations: Sequence[Mapping]) -> bool:
    return any(c["agent"] == row["agent"] and c["model"] == row["model"] for c in citations)


def findings(rep: Mapping) -> list[dict]:
    """The clear drops nobody has answered: the model is still the agent's main one, and no decision
    cites the comparison."""
    return [
        r
        for r in rep["changes"]
        if r["state"] == "clear_drop"
        and rep["current"].get(r["agent"]) == r["model"]
        and not cited(r, rep["citations"])
    ]


def test_reading(rep: Mapping, *, now: int) -> dict:
    """The capability's own test: the next NEXT_CHANGES changes, their verdicts, and a citation."""
    due = [r for r in rep["changes"] if r["since"] >= TEST_FROM][:NEXT_CHANGES]
    got = [r for r in due if r["state"] in DECIDED]
    used = [r for r in got if cited(r, rep["citations"])]
    line = (
        f"main-model changes since {capabilities.utc_date(TEST_FROM)}: {len(due)} of {NEXT_CHANGES}, "
        f"with a verdict {len(got)}, cited in a model decision {len(used)} (needs 1), stop {STOP}"
    )
    if len(got) == NEXT_CHANGES and used:
        return {"state": "pass", "line": line}
    late = capabilities.utc_date(now) > STOP
    missed = any(r["state"] in NO_VERDICT for r in due)
    return {"state": "fail" if late or missed else "waiting", "line": line}


def format_lines(rep: Mapping, *, now: int) -> list[str]:
    lines = []
    for r in rep["changes"]:
        (b, nb), (a, na) = r["before"], r["after"]
        head = f"{r['agent']} to {r['model']} on {capabilities.utc_date(r['since'])}: "
        rates = f"{b}/{nb} before, {a}/{na} after"
        if r["state"] == "no_baseline":
            lines.append(head + f"no comparison, {nb} of {BEFORE_MIN} rated runs before it")
        elif r["state"] == "waiting":
            lines.append(head + f"waiting, {rates} (reads at {AFTER_RUNS})")
        elif r["state"] == "replaced_first":
            lines.append(head + f"no verdict, replaced after {na} of {AFTER_RUNS} rated runs")
        elif r["state"] == "no_control":
            lines.append(
                head + f"no verdict, {rates}: no other agent kept one model through both periods"
            )
        else:
            others = f"others {r['others_change'] * 100:+.0f} pts in the same weeks"
            verdict = "CLEAR DROP" if r["state"] == "clear_drop" else "no clear drop"
            lines.append(
                head + f"{verdict}, {rates}, {others}, adjusted {r['change'] * 100:+.0f} pts "
                f"(p {r['p']:.3f})"
            )
    return [
        "main-model changes on live work: " + ("" if lines else "none in the lookback"),
        *(f"  {line}" for line in lines),
        f"  test: {test_reading(rep, now=now)['line']}",
    ]


def cite(agent: str, model: str, decision: str, *, now: int | None = None) -> dict:
    """Record that a model decision used this comparison. Refused where there is no verdict to use."""
    state = load_state()
    if not decision.strip():
        raise ValueError("a citation names the decision that used the comparison")
    match = [
        r
        for r in state.get("changes") or []
        if (r["agent"], r["model"]) == (agent, model) and r["state"] in DECIDED
    ]
    if not match:
        raise ValueError(f"no verdict is stored for {agent} {model}")
    row = {
        "agent": agent,
        "model": model,
        "decision": decision.strip(),
        "ts": int(time.time()) if now is None else now,
    }
    state.setdefault("citations", []).append(row)
    _save(state)
    return row


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("command", nargs="?", choices=("review", "cite"), default="review")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--agent", default="")
    ap.add_argument("--model", default="")
    ap.add_argument("--decision", default="")
    args = ap.parse_args(argv)
    if args.command == "cite":
        try:
            print(json.dumps(cite(args.agent, args.model, args.decision)))
        except ValueError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
        return 0
    now = int(time.time())
    rep = review(now=now)
    if args.write:
        _save(rep)
        capabilities.production_heartbeat(CAPABILITY_ID, "invocation", ref=ARTIFACT)
    print(json.dumps(rep, indent=1) if args.json else "\n".join(format_lines(rep, now=now)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
