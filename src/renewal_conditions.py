#!/usr/bin/env python3
"""Renewal conditions: the reader that ends a ledger hold when its measure completes.

A renewal (`capabilities.renew`) holds a ledger row past its expiry. The owner's standing rule is that a
next step is triggered by a criterion, and that a date is only the stop rule reporting "the condition
never arrived". Until 2026-12-07 a hold recorded nothing about what it waited for. The 13 KNOWN_GATES
rows renewed on 2026-10-04 therefore all waited for 2027-01-02, rows whose measure had already
completed included, and so did the tracker (stranske/Orchestrator#575) and the scheduled
`capability-program-check`.

A hold now carries a completion condition: a probe registered here (the named query), the decided
measure, its source and its thresholds (`capabilities.validate_condition`). `settle` is the periodic
reader. For every row with a pending condition (`capabilities.pending_condition`, the one predicate
both the count and the act use), it runs the probe and acts at the first read where the condition
completes, whatever the date:

  pass       -> `capabilities.settle_condition` keeps the row by renewing it from now, under every
                `renewal_blocker` rule. A refused renewal keeps the row to its current expiry and says why.
                While the hold still covers a fresh window the renewal waits, on the FIRST passing
                reading, saved against the hold; the probe is not read again.
  fail       -> the condition's pre-committed `on_fail`: retire, as a decision with `cause: "condition"`,
                or report.
  decided    -> a decision recorded after the hold already settled it; the reader writes the record.
  waiting    -> nothing; the line names the reading that keeps it open.
  unmeasured -> nothing; a probe that cannot read its source says so and never counts as a fail.
  cannot_arrive -> nothing; the condition depends on a row retired by decision. The stop rule still
                applies, and the line names it.

The holds of 2026-10-04 predate conditions, so MIGRATION gives each one the measure decided then. A
single `condition_attached` event is written at the first applying read, and only to a row whose newest
renewal is that one and carries no condition.

Pass number: `completed but still held N` in the line. After the first applying read it must be 0.

Usage:
  python3 renewal_conditions.py            # read only: the line; nothing is written
  python3 renewal_conditions.py --apply    # attach the 2026-10-04 conditions once, settle what completed
  python3 renewal_conditions.py --json     # the report as JSON (with or without --apply)
  python3 renewal_conditions.py --apply --line-out LOG   # the tick step: also append the line to LOG
  python3 renewal_conditions.py --selftest
Kill switch: ORCH_RENEWAL_CONDITIONS=0 makes --apply read-only (the line says so).
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

import capabilities

SWITCH = "ORCH_RENEWAL_CONDITIONS"
DAY = 86400
COMPLETED = ("pass", "fail")
STATES = ("pass", "fail", "decided", "waiting", "unmeasured", "cannot_arrive")


def _state_dir() -> Path:
    return Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator"))


def _program_artifact(name: str) -> Path:
    return _state_dir() / "capability-program" / name


def _reading(state: str, line: str, **extra: Any) -> dict[str, Any]:
    assert state in STATES, state
    return {"state": state, "line": line, **extra}


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _evidence_timestamp(value: Any, now: int) -> int | None:
    return value if type(value) is int and 0 < value <= now else None


# ---------------------------------------------------------------------------
# PROBES. Each reads the module that already owns its number and returns a reading. A probe never
# writes. Its window starts at `held_since` (the renewal), so evidence from before the hold never
# settles it. Unknown is `unmeasured`, never `fail`.
# ---------------------------------------------------------------------------


def completion_lineage_health(params: Mapping, *, held_since: int, now: int) -> dict:
    """completion-event-lineage KEEP: >99% of completion events accepted, graded links accruing."""
    import feedback

    share_min = float(params.get("accepted_share_min", 0.99))
    db = Path(feedback.DB_PATH).resolve()
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        total, accepted = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(validation_status = 'accepted'), 0) "
            "FROM completion_events WHERE created_ts >= ?",
            (held_since,),
        ).fetchone()
        graded = conn.execute(
            "SELECT COUNT(*) FROM influence_edges WHERE capability_id IS NOT NULL "
            "AND outcome_verdict IS NOT NULL AND created_ts >= ?",
            (held_since,),
        ).fetchone()[0]
    if not total:
        return _reading("unmeasured", "no completion events since the hold")
    share = accepted / total
    line = (
        f"accepted {accepted} of {total} ({share:.2%}) against >{share_min:.0%}; "
        f"graded capability edges since the hold {graded}"
    )
    return _reading("pass" if share > share_min and graded > 0 else "waiting", line)


def triage_shadow_pool(params: Mapping, *, held_since: int, now: int) -> dict:
    """role-triage M4: pool followed 30; top-1 merged+durable not below the rule pick on n >= 20."""
    import triage_shadow

    pool = int(params.get("followed_pool", triage_shadow.FOLLOWED_POOL))
    judged_min = int(params.get("judged_min", 20))
    data = triage_shadow.summary(since_ts=held_since)
    if data["malformed_rows"]:
        return _reading("unmeasured", f"malformed triage corpus rows {data['malformed_rows']}")
    followed = triage_shadow.pool_followed(since_ts=held_since)
    tri, rule = data["triage"], data["rule"]
    if not tri["judged"] or not rule["judged"]:
        return _reading(
            "waiting",
            f"followed {followed} of {pool}; judged triage {tri['judged']}, rule {rule['judged']}",
        )
    tri_rate = tri["merged_durable"] / tri["judged"]
    rule_rate = rule["merged_durable"] / rule["judged"]
    line = (
        f"followed {followed} of {pool}; triage top-1 {tri_rate:.1%} ({tri['judged']} judged) "
        f"against rule pick {rule_rate:.1%} ({rule['judged']} judged), minimum {judged_min}"
    )
    if followed < pool or tri["judged"] < judged_min:
        return _reading("waiting", line)
    return _reading("fail" if tri_rate < rule_rate else "pass", line)


def adjudicator_live_pool(params: Mapping, *, held_since: int, now: int) -> dict:
    """role-adjudicator M2: graded 20 live disputes; agreement against the merge rule's 0.75.

    Judged by the CURRENT policy on the current pool, the numbers `adjudicator_live.weekly_line`
    prints, never by a stored record. The 2026-11-22 retirement was written from a one-class pool,
    which the policy has since ruled neither retires nor qualifies (#1477), so settling on the record
    would retire the row on a verdict that outlived its evidence.
    """
    import adjudicator_live

    path = adjudicator_live.report_path()
    report = json.loads(path.read_text()) if path.exists() else {}
    rows = adjudicator_live._load_rows(path)
    adjudicator_live.refresh_truth(rows)
    eligible = []
    unknown_age = 0
    for row in rows:
        if (row.get("certification") or {}).get("status") != "certified" or row.get(
            "decision"
        ) not in {"uphold_blocker", "reject_blocker"}:
            continue
        # Retries and report refreshes cannot turn a pre-hold case into a new one.
        stamp = _evidence_timestamp(row.get("first_attempted_at", row.get("attempted_at")), now)
        if stamp is None:
            unknown_age += 1
        elif stamp >= held_since:
            eligible.append(row)
    summary = adjudicator_live.live_summary(eligible)
    policy = capabilities.adjudicator_live_policy(summary)
    line = (
        f"graded since the hold {summary['graded']} "
        f"(agree {summary['agree']}, disagree {summary['disagree']}); "
        f"current qualification {policy}"
    )
    retirement = report.get("retirement") or {}
    if retirement and policy != "retired":
        line += (
            f"; the retirement recorded {capabilities.utc_date(int(retirement.get('retired_at') or 0))}"
            " is not upheld by the current policy"
        )
    if unknown_age:
        return _reading("unmeasured", f"{line}; evidence age unknown for {unknown_age} case(s)")
    if policy == "retired":
        return _reading("fail", line)
    if policy == "qualified":
        return _reading("pass", line)
    return _reading("waiting", line)


def runtime_ac_real_defect(params: Mapping, *, held_since: int, now: int) -> dict:
    """runtime-ac-checks: one real defect caught with no false FAIL (the stop rule is the 'else retire').

    WHAT COUNTS (corrected 2026-12-12, owner decision; hollow tests added 2026-12-17, owner
    decision: a hollow finding counts once a later head or the merge passes that break check).
    `runtime_ac_gate.defect_audit` is the one
    definition: a real defect is a FAIL two independent observations agree on (a post-merge FAIL
    that reproduces on the default branch's tip, or a pre-merge head failure confirmed by a rerun on
    nodes CI does not collect and later repaired); a false FAIL is a named test graded FAIL whose
    own output said it passed. Until this date the probe read `audited - false` as real, which is
    the PRs whose named tests PASSED, and the 2026-12-11 reading "real 7" settled the hold on seven
    correct passes; that hold was reopened under this probe.

    Latched-gate check (CLAUDE.md, global). (1) What drains it: a post-merge recheck FAIL that
    reproduces on main's tip (durability_sweep, every sweep), or a confirmed pre-merge head failure
    that a later head or the merge commit passes (the keepalive ingest's shadow runs and the
    closer:pre-merge arm). (2) Both run while the hold is open: the hold blocks nothing; it is read,
    not obeyed. (3) One window: real and false are read from the same `since`. (4) When it can never
    pass, it says so: a false FAIL in the window reads `cannot_arrive` ("cannot pass before the stop
    rule"), never a silent `waiting`; an unread event plane reads `unmeasured`. A pass prints
    "real N ... false 0".
    """
    import runtime_ac_gate

    # The program re-grades a defect closed by a fix only on post-fix evidence (W8 protocol update 1:
    # false reopens before #1548 do not count), so audits are read from the later of the two.
    since = max(held_since, int(params.get("audits_since") or 0))
    audit = runtime_ac_gate.defect_audit(since=since, now=now)
    if "error" in audit:
        return _reading("unmeasured", f"gate events unreadable: {audit['error']}")
    real, false = audit["real"], audit["false"]
    states = audit["head_failures"]
    line = (
        f"real defects {real} (post-merge, reproduced on main's tip {len(audit['real_post_merge'])}; "
        f"pre-merge, confirmed then repaired {len(audit['real_pre_merge'])}; hollow tests "
        f"strengthened {len(audit.get('real_hollow_confirmed') or [])}), false FAIL {false}; "
        f"not counted: post-merge superseded {len(audit['superseded'])}, post-merge unconfirmed "
        f"{len(audit['post_merge_fail_unconfirmed'])}, head failures "
        + (", ".join(f"{k} {v}" for k, v in states.items()) or "none")
        + f"; executed {audit['executed_prs']} of {audit['prs']} PRs since "
        f"{capabilities.utc_date(since)}"
    )
    if false:
        return _reading("cannot_arrive", f"{line}; cannot pass before the stop rule (false FAIL)")
    return _reading("pass" if real >= 1 else "waiting", line)


def stage2_deficits_moved(params: Mapping, *, held_since: int, now: int) -> dict:
    """live-keepalive-supervisor: Stage-2 deficits move (below their 2026-10-04 values)."""
    import keepalive_supervisor
    import redirect_shadow

    baseline = dict(params.get("baseline") or {})
    path = redirect_shadow.CORPUS_PATH
    # A regenerated Stage-2 plan dates the snapshot, not the links or proposals it counts.
    events = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    if any(_evidence_timestamp(event.get("ts"), now) is None for event in events):
        return _reading("unmeasured", "Stage-2 corpus evidence age unknown")
    at_hold = redirect_shadow.summarize(path, events=[e for e in events if e["ts"] < held_since])
    current = redirect_shadow.summarize(path, events=events)
    previous = keepalive_supervisor._stage2_deficits(at_hold)["supervised_apply"]
    deficits = keepalive_supervisor._stage2_deficits(current)["supervised_apply"]
    if not baseline or any(key not in deficits for key in baseline):
        return _reading(
            "unmeasured", f"no supervised_apply deficits for {sorted(baseline)} in {path}"
        )
    now_bits = ", ".join(f"{key} {deficits[key]} (was {baseline[key]})" for key in sorted(baseline))
    moved = any(deficits[key] < min(int(baseline[key]), previous[key]) for key in baseline)
    return _reading("pass" if moved else "waiting", f"Stage-2 deficits: {now_bits}")


def lane_hook_uplift(params: Mapping, *, held_since: int, now: int) -> dict:
    """A lane-hook capability: its invoke arm against its hold arm on the lane's own outcome.

    It reads `lane_hooks.compare` and `lane_hooks.decide`, the comparison and the verdict that the lane
    hook's own review prints. One minimum per arm (`MIN_PER_ARM`) is defined once, so the hold and
    the hook cannot disagree about when there is enough evidence. Assignment continues while the row is
    held (the hold does not unbind the hook), so the judged counts can grow while the condition is
    open. The waiting line prints both arms' judged and maturing counts, zeros included.
    """
    import lane_hooks

    hook, capability = str(params.get("hook") or ""), str(params.get("capability") or "")
    if not hook or not capability:
        return _reading("unmeasured", "lane_hook_uplift needs params hook and capability")
    cmp = lane_hooks.compare(hook, capability, now=now)
    if "unmeasured" in cmp:
        return _reading("unmeasured", f"{hook} {capability}: {cmp['unmeasured']}")
    i, h = cmp["invoke"], cmp["hold"]

    def arm(name: str, row: Mapping) -> str:
        rate = f"{row['success'] / row['judged']:.0%}" if row["judged"] else "no rate"
        return (
            f"{name} {row['success']}/{row['judged']} judged ({rate}; "
            f"{row.get('maturing', 0)} maturing)"
        )

    uplift = cmp.get("uplift")
    need = cmp.get("per_arm_for_min_uplift")
    line = (
        f"{hook} {capability}: {arm('invoke', i)} against {arm('hold', h)}; "
        f"minimum {lane_hooks.MIN_PER_ARM} judged per arm"
        + ("" if uplift is None else f"; uplift {uplift:+.0%}")
        + ("" if not need else f"; a {lane_hooks.MIN_UPLIFT:.0%} uplift needs ~{need} per arm")
    )
    verdict = lane_hooks.decide(cmp, "active")
    if verdict == "short":
        return _reading("waiting", line)
    return _reading("fail" if verdict == "retire" else "pass", line)


def lane_verdict_bar(params: Mapping, *, held_since: int, now: int) -> dict:
    """A lane-hook capability on its pre-registered verdict bar (`lane_hooks.bar_reading`), the reading
    the weekly review prints and freezes. PASS completes the hold; NOT MET fails it, and so does a bar
    still short at its stop: the owner decided on 2026-12-23 that without a clear gain by then the two
    stall notes stop. An unread source is unmeasured, never a verdict."""
    import copy

    import lane_hooks

    hook, capability = str(params.get("hook") or ""), str(params.get("capability") or "")
    if not hook or not capability:
        return _reading("unmeasured", "lane_verdict_bar needs params hook and capability")
    if lane_hooks.bar_for(hook, capability)["kind"] != "clean":
        return _reading("unmeasured", f"{hook} {capability}: its bar is not a clean-delivery bar")
    # A copy: the weekly review alone writes the frozen verdict and the kept results.
    entry = copy.deepcopy((lane_hooks.load_state().get(hook) or {}).get(capability) or {})
    got = lane_hooks.bar_reading(hook, capability, {}, status="active", now=now, entry=entry)
    line = f"{hook} {capability}{lane_hooks.format_bar(got)}"
    if "unmeasured" in got:
        return _reading("unmeasured", line)
    if got["state"] == "never_arrived":
        return _reading("fail", line)
    if got["state"] == "decided":
        return _reading("pass" if got["frozen"]["verdict"] == "PASS" else "fail", line)
    return _reading("waiting", line)


def exploration_arms(params: Mapping, *, held_since: int, now: int) -> dict:
    """thompson-hybrid-routing: >= N graded runs per arm, then durability per arm against the control."""
    import exploration_review

    graded_min = int(params.get("graded_min", 100))
    arm, control = params.get("arm", "thompson-hybrid"), params.get("control", "epsilon-greedy")
    evidence = exploration_review._recorded_exploration_evidence(since_ts=held_since)
    if evidence.get("evidence_error"):
        return _reading(
            "unmeasured", f"exploration evidence unreadable: {evidence['evidence_error']}"
        )
    rows = {row["mode"]: row for row in evidence.get("mode_counts") or []}
    a, c = rows.get(arm) or {}, rows.get(control) or {}

    def bit(name: str, row: Mapping) -> str:
        rate = row.get("durable_rate")
        rate_text = "unmeasured" if rate is None else f"{rate:.1%}"
        return f"{name} graded {row.get('graded_runs', 0)} durable {rate_text}"

    line = f"{bit(arm, a)}; {bit(control, c)}; minimum {graded_min} graded per arm since the hold"
    if min(a.get("graded_runs", 0), c.get("graded_runs", 0)) < graded_min:
        return _reading("waiting", line)
    if a.get("durable_rate") is None or c.get("durable_rate") is None:
        return _reading("waiting", line)
    return _reading("fail" if a["durable_rate"] < c["durable_rate"] else "pass", line)


def strategy_comparison(params: Mapping, *, held_since: int, now: int) -> dict:
    """strategy-experiments: the pair against the best single over 20 fair pairs (owner, 2026-12-23).

    The window is the test's own (`strategy_experiment.PAIR_TEST_SINCE`), not the renewal's: the
    decision counts the fair pairs reviewed under the current reviewer instructions. Cost is reported on the weekly
    review's strategy line and never decides."""
    import strategy_experiment

    test = strategy_experiment.pair_test(now=now)
    pairs = test["wins"] + test["non_wins"]
    line = (
        f"wins {test['wins']} of {pairs} fair pairs against the best single (pass at "
        f"{strategy_experiment.PAIR_TEST_WINS} of {strategy_experiment.PAIR_TEST_PAIRS}, fail at "
        f"{strategy_experiment.PAIR_TEST_PAIRS - strategy_experiment.PAIR_TEST_WINS + 1} non-wins); "
        f"{test['unchanged']} returned unchanged by the reviewer; "
        f"{test['pending']} awaiting a score; "
        f"{test['unscored']} fielded without a fair score"
    )
    return _reading(test["verdict"] or "waiting", line)


def _campaign_row_durable(row: Mapping, merged_prs: list[dict]) -> tuple[bool | None, str | None]:
    """One merged campaign row's durability: Brain's verdict, else the artifact's, else None.

    The artifact's `durable` is a copy of `codemod_lane.campaign_measure`, refreshed only when the
    lane revalidates a campaign, which is the work the hold is about. The six rows of 2026-10 were
    written before Brain judged them, so the copy said "unjudged" while Brain held six verdicts.
    The probe therefore asks the lane's own measure, the same function and the same evidence, and
    keeps the copy only for a row Brain cannot judge (no target, or no attributed outcome).

    Returns (verdict, error). A measure that raised falls back to the copy too, but `error` names
    the row, and the probe's line says how many rows were counted that way.
    """
    error = None
    target = row.get("target")
    if isinstance(target, str) and "#" in target:
        import codemod_lane  # noqa: PLC0415 - the lane owns the durability measure

        try:
            verdict = codemod_lane.campaign_measure(target, merged_prs).get("durable")
        except (KeyError, TypeError, ValueError) as exc:
            verdict, error = None, f"{target} {type(exc).__name__}"
        if verdict is not None:
            return verdict is True, None
    stored = row.get("durable")
    return (None if stored is None else stored is True), error


def codemod_campaign_durable(params: Mapping, *, held_since: int, now: int) -> dict:
    """range-lane-rollout: N campaign PRs merged and durable."""
    need = int(params.get("durable_min", 6))
    path = _program_artifact("codemod-campaign.json")
    repos = (_load_json(path).get("repos") or {}).values()
    merged = []
    measure_errors = []
    unknown_age = 0
    for row in repos:
        if not row.get("merged"):
            continue
        # Durability is aggregated over the repo's linked delivery PRs, so every
        # merged PR contributing to that verdict must be in the hold's window.
        merged_prs = [pr for pr in row.get("delivery_prs") or [] if pr.get("state") == "MERGED"]
        try:
            dates = [datetime.fromisoformat(pr["mergedAt"]) for pr in merged_prs]
        except (KeyError, TypeError, ValueError):
            dates = []
        if not dates or any(d.tzinfo is None or not 0 < d.timestamp() <= now for d in dates):
            unknown_age += 1
        elif all(d.timestamp() >= held_since for d in dates):
            verdict, error = _campaign_row_durable(row, merged_prs)
            merged.append(verdict)
            if error:
                measure_errors.append(error)
    judged = [verdict for verdict in merged if verdict is not None]
    durable = sum(1 for verdict in judged if verdict)
    line = f"merged since the hold {len(merged)}, durability judged {len(judged)}, durable {durable} of {need}"
    if measure_errors:
        line += (
            f"; Brain's measure failed for {len(measure_errors)} row(s), the artifact's verdict "
            f"counted instead ({', '.join(measure_errors[:3])})"
        )
    if durable >= need:
        return _reading("pass", line)
    if unknown_age:
        return _reading("unmeasured", f"{line}; merge times unknown for {unknown_age} repo(s)")
    if merged and not judged:
        return _reading("unmeasured", f"{line}; neither Brain nor the artifact records durability")
    if len(merged) >= need and durable + (len(merged) - len(judged)) < need:
        return _reading("fail", line)
    return _reading("waiting", line)


ACCEPTED_TRIAL_IDENTITY = frozenset({"provider_verified", "cli_reported"})


def model_changes_read(params: Mapping, *, held_since: int, now: int) -> dict:
    """local-model-profile-trial (owner, 2026-12-23): each of the next three main-model changes gets a
    verdict from live work, and at least one is cited in a model decision, by the stop."""
    import model_change_review

    path = model_change_review.state_path()
    if not path.exists():
        return _reading("unmeasured", "no main-model comparison has been written yet")
    got = model_change_review.test_reading(model_change_review.load_state(path), now=now)
    return _reading(got["state"], got["line"])


def profile_trial_complete(params: Mapping, *, held_since: int, now: int) -> dict:
    """local-model-profile-trial: >= N instances, quality per profile, an accepted identity."""
    need = int(params.get("instances_min", 6))
    trial = _load_json(_program_artifact("profile-trial.json"))
    import model_profile_trial  # noqa: PLC0415 - the summary's writer owns the fixture rule

    if model_profile_trial.is_fixture_summary(trial):
        return _reading(
            "unmeasured", "no real trial yet: the trial summary holds test-fixture data"
        )
    quality = trial.get("quality_by_profile") or {}
    rated = sum(1 for value in quality.values() if value not in (None, "n/a"))
    instances = int(trial.get("instance_count") or 0)
    # Owner decision 2026-12-20: a CLI-reported identity is enough for placement advice, so it
    # satisfies the condition; only an unverified one does not (`trial_identity_basis`).
    basis = trial.get("identity_basis") or (
        "provider_verified" if trial.get("identity_verified") is True else "unverified"
    )
    verified = basis in ACCEPTED_TRIAL_IDENTITY
    line = (
        f"instances {instances} of {need}, quality rated {rated} of {len(quality)} profiles, "
        f"identity {basis}"
    )
    trial_created = _evidence_timestamp(trial.get("trial_created_ts"), now)
    if trial_created is None:
        return _reading("unmeasured", f"{line}; trial creation time unknown")
    if trial_created < held_since:
        return _reading("waiting", f"{line}; trial predates the hold")
    complete = instances >= need and verified and quality and rated == len(quality)
    return _reading("pass" if complete else "waiting", line)


# A promotion that has LAUNCHED left `evaluated` for synthesis (`synth_running`), or, as a direct winner
# that needs no synthesis, went straight to `candidate_ready` (synthesis_promotion.transition).
LAUNCHED_PHASES = frozenset({"synth_running", "candidate_ready"})


def synthesis_next_launch(params: Mapping, *, held_since: int, now: int) -> dict:
    """synthesis-promotion: the next experiment evaluated after the hold launches within a day."""
    import exp_abcd

    within = int(float(params.get("within_days", 1)) * DAY)
    first: tuple[int, str, list] | None = None
    for name in glob.glob(str(Path(exp_abcd.EXP_DIR) / "*" / "synthesis-promotion.json")):
        history = _load_json(Path(name)).get("phase_history") or []
        exp_id = Path(name).parent.name
        for phase in history:
            if phase.get("to") != "evaluated":
                continue
            ts = _evidence_timestamp(phase.get("ts"), now)
            if ts is None:
                return _reading("unmeasured", f"{exp_id}: evaluation time unknown")
            if ts >= held_since and (first is None or ts < first[0]):
                first = (ts, exp_id, history)
            break
    if first is None:
        return _reading("waiting", "no experiment evaluated since the hold")
    ts, exp_id, history = first
    for phase in history:
        if phase.get("to") not in LAUNCHED_PHASES:
            continue
        launch = _evidence_timestamp(phase.get("ts"), now)
        if launch is None:
            return _reading("unmeasured", f"{exp_id}: launch time unknown")
        if ts <= launch <= ts + within:
            return _reading(
                "pass",
                f"{exp_id} evaluated {capabilities.utc_date(ts)}, launched in {launch - ts}s",
            )
    if now - ts > within:
        return _reading(
            "fail", f"{exp_id} evaluated {capabilities.utc_date(ts)}, not launched within a day"
        )
    return _reading(
        "waiting", f"{exp_id} evaluated {capabilities.utc_date(ts)}, launch window open"
    )


SWITCH_REVIEW_ARTIFACT = "switch-review.json"
VALUE_CHAIN_DEFAULT_FIELDS = ("usable", "acted_on")


def value_chain_measured(params: Mapping, *, held_since: int, now: int) -> dict:
    """A row revived because its value chain was UNMEASURED: the weekly monitor now measures it.

    Owner decisions 2026-12-20 (capability-propensity, research-usage-guard): both ran every day
    after their expiry retired them, and the monitor could not say whether anything used their
    output (usable / acted_on unmeasured). The hold ends when a weekly review written after the
    renewal prints an integer for every named field. A measured ZERO completes the condition: it is
    the measurement the hold waited for, and the next expiry judges it (`renewal_blocker`). None is
    unknown and keeps the hold waiting; it never reads as a fail.

    Reads `$ORCH_STATE_DIR/switch-review.json`, the artifact the tick's weekly switch-review step
    writes whether or not this row is held, so the condition's drain runs while the hold is open
    (latched-gate check, the lesson of `codemod_campaign_durable`: a probe that reads a cache names
    the cache's writer). A review from before the renewal never settles it.
    """
    capability = str(params.get("capability") or "")
    if not capability:
        return _reading("unmeasured", "value_chain_measured needs param capability")
    fields = [str(f) for f in (params.get("fields") or VALUE_CHAIN_DEFAULT_FIELDS)]
    path = _state_dir() / SWITCH_REVIEW_ARTIFACT
    try:
        review = _load_json(path)
    except (OSError, ValueError) as exc:
        return _reading("unmeasured", f"no readable weekly review at {path}: {exc!r}"[:200])
    chain = review.get("value_chain") if isinstance(review, Mapping) else None
    if not isinstance(chain, Mapping):
        return _reading("unmeasured", f"{path.name} carries no value_chain section")
    written = _evidence_timestamp(chain.get("generated_at"), now)
    if written is None:
        return _reading("unmeasured", f"{path.name}: value-chain time unknown")
    date = capabilities.utc_date(written)
    if written < held_since:
        return _reading(
            "waiting", f"{capability}: the latest weekly review ({date}) predates the hold"
        )
    row = next(
        (
            r
            for r in chain.get("rows") or []
            if isinstance(r, Mapping) and r.get("capability") == capability
        ),
        None,
    )
    if row is None:
        return _reading("unmeasured", f"{capability}: no row in the {date} weekly review")
    values = {name: row.get(name) for name in fields}
    line = (
        f"{capability} "
        + "; ".join(
            f"{name} {value if type(value) is int else 'unmeasured'}"
            for name, value in values.items()
        )
        + f" in the {date} weekly review"
    )
    measured = all(type(value) is int for value in values.values())
    return _reading("pass" if measured else "waiting", line)


def admission_catches(params: Mapping, *, held_since: int, now: int) -> dict:
    """capability-admission-gate (owner, 2026-12-25): one real catch before five new capabilities or the
    stop, else it retires."""
    import admission_catches as catches

    got = catches.reading(now=now, stop=_stop_ts(params))
    return _reading(got["state"], got["line"])


def campaign_batches(params: Mapping, *, held_since: int, now: int) -> dict:
    """codemod-campaign (owner, 2026-12-25): the recipe side faster, with no more repairs, in each of the
    next three batches, else it retires."""
    import campaign_trial

    got = campaign_trial.bar_reading(
        campaign_trial.batch_verdicts(now=now, since=campaign_trial.BAR_FROM), now=now
    )
    return _reading(got["state"], got["line"])


def monitor_improvements(params: Mapping, *, held_since: int, now: int) -> dict:
    """value-chain-monitor (owner, 2026-12-25): three capabilities changed and then better by the stop,
    else it is cut back to a short list of what is broken. Reads the weekly review's own row."""
    need, since = int(params.get("need", 3)), int(params["since"])
    path = _state_dir() / SWITCH_REVIEW_ARTIFACT
    chain = _load_json(path).get("value_chain") or {}
    written = _evidence_timestamp(chain.get("generated_at"), now)
    row: Mapping = next(
        (r for r in chain.get("rows") or [] if r.get("capability") == "value-chain-monitor"), {}
    )
    improved = row.get("improved")
    if written is None or not isinstance(improved, Mapping):
        return _reading("unmeasured", f"{path.name}: no improvement list for the monitor's own row")
    names = sorted(cid for cid, ts in improved.items() if int(ts) >= since)
    line = (
        f"capabilities improved {len(names)} of {need} ({', '.join(names) or 'none'}) in the "
        f"{capabilities.utc_date(written)} weekly review"
    )
    if len(names) >= need:
        return _reading("pass", line)
    stop = _stop_ts(params)
    return _reading("fail" if stop is not None and now >= stop else "waiting", line)


def guard_no_false_alarm(params: Mapping, *, held_since: int, now: int) -> dict:
    """research-usage-guard (owner, 2026-12-25): no false alarm for 30 days, from the Brain."""
    import research_usage_guard

    days = int(params.get("days", 30))
    since = int(params["since"])
    got = research_usage_guard.false_alarms(since=since, now=now)
    seen = (now - since) // DAY
    line = (
        f"false alarms {len(got['false'])}, real alarms {len(got['real'])} in {seen} of {days} days"
    )
    if got["false"]:
        return _reading("fail", f"{line}: {', '.join(got['false'][:5])}")
    return _reading("pass" if seen >= days else "waiting", line)


def _stop_ts(params: Mapping) -> int | None:
    """The date after which a test still short has failed, from the condition's own params."""
    stop = params.get("stop_at")
    return None if stop is None else int(stop)


PROBES: dict[str, Callable[..., dict]] = {
    "admission_catches": admission_catches,
    "campaign_batches": campaign_batches,
    "monitor_improvements": monitor_improvements,
    "guard_no_false_alarm": guard_no_false_alarm,
    "value_chain_measured": value_chain_measured,
    "completion_lineage_health": completion_lineage_health,
    "triage_shadow_pool": triage_shadow_pool,
    "adjudicator_live_pool": adjudicator_live_pool,
    "runtime_ac_real_defect": runtime_ac_real_defect,
    "stage2_deficits_moved": stage2_deficits_moved,
    "lane_hook_uplift": lane_hook_uplift,
    "lane_verdict_bar": lane_verdict_bar,
    "exploration_arms": exploration_arms,
    "strategy_comparison": strategy_comparison,
    "codemod_campaign_durable": codemod_campaign_durable,
    "profile_trial_complete": profile_trial_complete,
    "model_changes_read": model_changes_read,
    "synthesis_next_launch": synthesis_next_launch,
}


# ---------------------------------------------------------------------------
# MIGRATION: the measures decided for the 13 holds of 2026-10-04, quoted from their records. The
# three rows the owner later retired by decision (2026-11-28) carry their measure with no probe; the
# reader records them as `decided`.
# ---------------------------------------------------------------------------

MIGRATED_RENEWAL_DATE = "2026-10-04"
DECISIONS = "Audits/Orchestrator/2026-10-04-gate-renewal-decisions.md"
POOLS = "capability-program-check pool table (owner decision 2026-10-17)"
UNITS = "Audits/Orchestrator/2026-10-04-capability-program.md, Test units"

MIGRATION: dict[str, dict[str, Any]] = {
    "role-redirect": {
        "probe": None,
        "measure": "one usable proposal on a real stall acted on by the apply path, else retire",
        "source": f"{DECISIONS}, Decided",
        "on_fail": "retire",
    },
    "synthesis-promotion": {
        "probe": "synthesis_next_launch",
        "measure": "the next evaluated experiment launches within a day",
        "source": f"{DECISIONS}, Decided",
        "params": {"within_days": 1},
    },
    "completion-event-lineage": {
        "probe": "completion_lineage_health",
        "measure": ">99% accepted, graded links still accruing",
        "source": f"{DECISIONS}, Decided",
        "params": {"accepted_share_min": 0.99},
    },
    "live-keepalive-supervisor": {
        "probe": "stage2_deficits_moved",
        "measure": "Stage-2 deficits move once role-redirect's fix lands",
        "source": "its 2026-10-04 renewal reason",
        # The supervised_apply deficits that had been pinned since 2026-08 when the hold was decided.
        # Unreachable once role-redirect was retired by decision (cannot_arrive). By owner decision
        # 2026-12-11 the hold is renewed with `lane_hook_uplift` on closer:stall instead; this entry
        # stays as the record of what the 2026-10-04 hold waited for.
        "params": {"baseline": {"synced_role_outcomes": 5, "linked_disagreements": 3}},
        "depends_on": "role-redirect",
    },
    "runtime-ac-checks": {
        "probe": "runtime_ac_real_defect",
        "measure": "one real defect caught with no false FAIL, else retire",
        "source": "its 2026-10-04 renewal reason; post-fix window from the W8 check (2026-12-06)",
        "params": {
            "audits_since": 1796000577
        },  # stranske/Orchestrator#1548 merged 2026-11-30T01:02:57Z
        "on_fail": "retire",
    },
    "role-decomposer": {
        "probe": None,
        "measure": "the size -> delivery-quality join decides whether the role is wired",
        "source": f"{DECISIONS}, owner decisions on the ten held rows",
    },
    "role-prompt": {
        "probe": None,
        "measure": "20 role-authored bodies: validator pass rate against hand bodies",
        "source": POOLS,
    },
    "role-adjudicator": {
        "probe": "adjudicator_live_pool",
        "measure": "graded 20 live disputes; agreement against the merge rule's 0.75",
        "source": POOLS,
        "on_fail": "retire",
    },
    "role-triage": {
        "probe": "triage_shadow_pool",
        "measure": "followed 30; top-1 merged+durable not below the rule pick on n >= 20",
        "source": POOLS,
        "params": {"followed_pool": 30, "judged_min": 20},
        "on_fail": "retire",
    },
    "thompson-hybrid-routing": {
        "probe": "exploration_arms",
        "measure": ">=100 graded runs per arm; PASS and durability per arm",
        "source": f"{UNITS}, U-TH",
        "params": {"graded_min": 100, "arm": "thompson-hybrid", "control": "epsilon-greedy"},
    },
    "strategy-experiments": {
        "probe": "strategy_comparison",
        "measure": "scored comparison with cost",
        "source": f"{UNITS}, U-SE",
        "params": {"arm": "pair", "control": "single"},
    },
    "range-lane-rollout": {
        "probe": "codemod_campaign_durable",
        "measure": "6 PRs merged and durable vs the hand-filed equivalent; cost",
        "source": f"{UNITS}, U-CM",
        "params": {"durable_min": 6},
    },
    "local-model-profile-trial": {
        "probe": "profile_trial_complete",
        "measure": ">=6 instances on a work shape and quality per profile; CLI-reported identity "
        "accepted for placement advice (owner decision 2026-12-20)",
        "source": f"{UNITS}, U-PT",
        "params": {"instances_min": 6},
    },
}


def migration_due(capability_id: str, cap: Mapping) -> dict | None:
    """MIGRATION's condition when this row's newest renewal is the 2026-10-04 one and carries none."""
    condition = MIGRATION.get(capability_id)
    if condition is None:
        return None
    for event in reversed(cap.get("event_history") or []):
        kind = event.get("type")
        if kind in (capabilities.CONDITION_ATTACHED_EVENT, capabilities.CONDITION_SETTLED_EVENT):
            return None
        if kind == capabilities.RENEWAL_EVENT:
            if event.get("condition"):
                return None
            if capabilities.utc_date(int(event["timestamp"])) != MIGRATED_RENEWAL_DATE:
                return None
            return condition
    return None


# ---------------------------------------------------------------------------
# THE READER
# ---------------------------------------------------------------------------


def _retired_by_decision(cap: Mapping | None) -> bool:
    if not cap:
        return False
    return cap.get("status") == "retired" and capabilities.expiry_retirement(dict(cap)) is None


def _read_row(capability_id: str, held: Mapping, ledger: Mapping, *, now: int) -> dict:
    condition = held["condition"]
    if held.get("decision") is not None:
        decision = held["decision"]
        refs = ", ".join(decision.get("evidence_refs") or []) or "no ref recorded"
        return _reading(
            "decided",
            f"{decision.get('to')} by decision ({refs}), "
            f"last recorded {capabilities.utc_date(int(decision['timestamp']))}",
        )
    passed = held.get("passed")
    if passed is not None:
        # The first read that completed the condition decided it; only the renewal waits.
        return _reading("pass", str(passed["reading"]), passed_at=int(passed["timestamp"]))
    depends = condition.get("depends_on")
    if depends and _retired_by_decision(ledger.get(depends)):
        return _reading("cannot_arrive", f"depends on {depends}, which was retired by decision")
    probe = PROBES.get(condition.get("probe") or "")
    if probe is None:
        return _reading("unmeasured", f"no registered probe {condition.get('probe')!r}")
    try:
        return probe(condition.get("params") or {}, held_since=int(held["held_since"]), now=now)
    except Exception as exc:  # noqa: BLE001 -- an unreadable source is unmeasured, never a fail
        return _reading("unmeasured", f"{type(exc).__name__}: {exc}"[:300])


def read(*, now: int | None = None, path: Path | None = None) -> dict:
    """Every pending condition with its reading. Writes nothing."""
    now = int(time.time() if now is None else now)
    path = Path(path or capabilities.REG)
    report: dict[str, Any] = {"status": "ok", "generated_at": now, "rows": []}
    if not path.exists():
        return {**report, "status": "unknown", "measurement": f"no capability ledger at {path}"}
    try:
        ledger = capabilities.load_declared(path)
    except Exception as exc:  # noqa: BLE001
        return {
            **report,
            "status": "unknown",
            "measurement": f"ledger unreadable ({type(exc).__name__}: {exc})",
        }
    for cid, cap in sorted(ledger.items()):
        held = capabilities.pending_condition(cap)
        attach = None
        if held is None:
            attach = migration_due(cid, cap)
            if attach is None:
                continue
            # Read it as it will stand once attached: the same predicate, on the history plus the
            # attachment the applying read writes.
            attached = {"type": capabilities.CONDITION_ATTACHED_EVENT, "condition": attach}
            held = capabilities.pending_condition(
                {"event_history": [*cap["event_history"], attached]}
            )
            if held is None:
                continue
        reading = _read_row(cid, held, ledger, now=now)
        stop_rule = held.get("stop_rule")
        report["rows"].append(
            {
                "capability_id": cid,
                "status": cap.get("status"),
                "probe": held["condition"].get("probe"),
                "measure": held["condition"].get("measure"),
                "held_since": held["held_since"],
                "renewal_id": held["renewal_id"],
                "stop_rule": stop_rule,
                "stop_rule_on": capabilities.utc_date(int(stop_rule)) if stop_rule else None,
                "attach": attach,
                "never_arrived": stop_rule is not None
                and now >= int(stop_rule)
                and reading["state"] not in COMPLETED + ("decided",),
                **reading,
            }
        )
    return _count(report)


def _count(report: dict) -> dict:
    rows = report["rows"]
    counts = {state: sum(1 for r in rows if r["state"] == state) for state in STATES}
    report["counts"] = counts
    report["completed_held"] = counts["pass"] + counts["fail"]
    report["never_arrived"] = sum(1 for r in rows if r.get("never_arrived"))
    return report


def _acting_index(now: int, ids: list[str]) -> dict[str, int | None]:
    """The monitor's rolling `acted_on` per row: the renewal currency `renewal_blocker` enforces."""
    try:
        import feedback
        import value_chain_monitor

        index, _reason = value_chain_monitor.acted_on_index(feedback.DB_PATH, now, ids)
    except Exception:  # noqa: BLE001 -- unmeasured never blocks
        return {}
    if index is None:
        return {}
    return {cid: (None if (v := index.get(cid, 0)) is None else int(v)) for cid in ids}


def settle(
    *,
    now: int | None = None,
    path: Path | None = None,
    env: Mapping[str, str] | None = None,
    acting: Mapping[str, int | None] | None = None,
) -> dict:
    """Attach the 2026-10-04 conditions once, then act on every condition that completed.

    Returns the report with `applied`, `settled` and the AFTER counts. `completed_held` is recomputed
    from the ledger with `capabilities.pending_condition`, the same predicate the act used.
    """
    env = os.environ if env is None else env
    now = int(time.time() if now is None else now)
    path = Path(path or capabilities.REG)
    report = read(now=now, path=path)
    report["applied"] = False
    report["settled"] = []
    report["errors"] = []
    if report["status"] != "ok":
        return report
    if str(env.get(SWITCH, "1")).strip().lower() in {"0", "false", "no", "off"}:
        report["disabled"] = f"{SWITCH}=0"
        return report
    report["applied"] = True
    completed = [r for r in report["rows"] if r["state"] in COMPLETED + ("decided",)]
    index = (
        dict(acting)
        if acting is not None
        else _acting_index(now, [r["capability_id"] for r in completed])
    )
    for row in report["rows"]:
        cid = row["capability_id"]
        try:
            if row.get("attach") is not None:
                capabilities.attach_condition(
                    cid,
                    row["attach"],
                    source=f"renewal_conditions.MIGRATION ({row['attach']['source']})",
                    path=path,
                    timestamp=now,
                    expected_renewal_id=row["renewal_id"],
                )
            if row["state"] in COMPLETED + ("decided",):
                done = capabilities.settle_condition(
                    cid,
                    verdict=row["state"],
                    reading=row["line"],
                    path=path,
                    timestamp=now,
                    acting=index.get(cid),
                    expected_renewal_id=row["renewal_id"],
                )
                report["settled"].append(done)
        except Exception as exc:  # noqa: BLE001 -- one row's failure must not drop the others
            report["errors"].append(
                {"capability_id": cid, "error": f"{type(exc).__name__}: {exc}"[:300]}
            )
    # AFTER: the rows the act was meant to drain, judged again by the act's own predicate.
    # Only the SAME renewal event still pending counts as undrained; a replacement renewal discards
    # the stale reading and has not completed.
    after = capabilities.load(path, create=False)
    still = [
        r["capability_id"]
        for r in completed
        if r["state"] in COMPLETED
        and (after_held := capabilities.pending_condition(after.get(r["capability_id"]) or {}))
        is not None
        and after_held["renewal_id"] == r["renewal_id"]
    ]
    report["completed_held_before"] = report["completed_held"]
    report["completed_held"] = len(still)
    report["still_held"] = still
    return report


def format_line(report: Mapping) -> str:
    """The one line, blocking and drainable together. It always prints, drained included."""
    if report.get("status") != "ok":
        return (
            f"renewal conditions: NOT MEASURED — {report.get('measurement', 'no reason recorded')}"
        )
    c = report["counts"]
    held = c["waiting"] + c["unmeasured"] + c["cannot_arrive"]
    settled = report.get("settled") or []
    actions: dict[str, int] = {}
    for done in settled:
        if done.get("settled"):
            actions[done["action"]] = actions.get(done["action"], 0) + 1
    line = (
        f"renewal conditions: completed but still held {report['completed_held']}"
        f" (read pass {c['pass']}, fail {c['fail']}, decided {c['decided']}); "
        f"held open {held} (waiting {c['waiting']}, unmeasured {c['unmeasured']}, "
        f"cannot arrive {c['cannot_arrive']}); stop rule passed, never arrived {report['never_arrived']}"
    )
    if report.get("applied"):
        bits = ", ".join(f"{k} {v}" for k, v in sorted(actions.items())) or "none"
        line += f"; settled this read {sum(actions.values())} ({bits})"
        if report.get("errors"):
            line += f"; errors {len(report['errors'])}"
    else:
        line += f"; read only{' (' + report['disabled'] + ')' if report.get('disabled') else ''}"
    return line


def format_lines(report: Mapping) -> list[str]:
    lines = [
        "## Renewal conditions (a hold ends when its measure completes; the date is its stop rule)",
        "",
    ]
    lines.append(f"  {format_line(report)}")
    for row in report.get("rows") or []:
        lines.append(
            f"    {row['capability_id']}: {row['state']} — {row['line']} "
            f"[{row.get('probe') or 'no probe'}; stop rule {row.get('stop_rule_on') or 'none'}]"
        )
    for done in report.get("settled") or []:
        if done.get("settled"):
            detail = f" ({done['detail']})" if done.get("detail") else ""
            lines.append(
                f"    settled {done['capability_id']}: {done['verdict']} -> {done['action']}{detail}"
            )
    for err in report.get("errors") or []:
        lines.append(f"    ERROR {err['capability_id']}: {err['error']}")
    return lines + [""]


# ---------------------------------------------------------------------------
# selftest: a private ledger, one stub probe.
# ---------------------------------------------------------------------------


def _selftest() -> None:
    with tempfile.TemporaryDirectory(prefix="renewal-conditions-") as td:
        ledger = Path(td) / "capabilities.json"
        row = capabilities._blank_capability("plain")
        row.update(status="wired", expiry=1_000)
        capabilities.save({"plain": row}, ledger)
        PROBES["_stub"] = lambda params, **_: _reading(params.get("state", "waiting"), "stub")
        try:
            capabilities.renew(
                "plain",
                reason="hold",
                evidence_refs=["x"],
                path=ledger,
                timestamp=900,
                condition={
                    "probe": "_stub",
                    "measure": "m",
                    "source": "s",
                    "params": {"state": "waiting"},
                },
            )
            waiting = settle(now=1_000, path=ledger, env={}, acting={})
            assert waiting["counts"]["waiting"] == 1 and waiting["completed_held"] == 0, waiting
            # The drained voice, by construction: a measured zero, never NOT MEASURED.
            assert "completed but still held 0" in format_line(waiting), format_line(waiting)
            missing = read(now=1_000, path=Path(td) / "absent.json")
            assert format_line(missing).startswith("renewal conditions: NOT MEASURED"), missing
        finally:
            PROBES.pop("_stub", None)
    print(
        "renewal_conditions selftest: OK (waiting stays held, drained line, NOT MEASURED distinct)"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--apply", action="store_true", help="attach and settle (default: read only)"
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--line-out", type=Path, help="append '<UTC time> <line>' to this file")
    args = parser.parse_args(argv)
    if args.selftest:
        _selftest()
        return 0
    report = settle() if args.apply else read()
    if args.line_out:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with args.line_out.open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp} {format_line(report)}\n")
    if args.json:
        print(json.dumps({**report, "line": format_line(report)}, indent=2, default=str))
    else:
        print("\n".join(format_lines(report)))
    return 0 if report.get("status") == "ok" and not report.get("errors") else 1


if __name__ == "__main__":
    # `capabilities.validate_condition` imports this module by name; run as a script, it must find
    # THIS copy (and its PROBES), not import a second one.
    sys.modules.setdefault("renewal_conditions", sys.modules[__name__])
    sys.exit(main())
