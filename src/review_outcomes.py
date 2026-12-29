#!/usr/bin/env python3
"""Outcomes for REVIEW runs: a closer-judge decision graded by what became of the merge it judged.

WHY THIS EXISTS (P3 part B, measured 2026-11-27 on the live Brain, runs since 2026-11-10 14:00Z).
Every `task_type='review'` run is an offload (2,017 of them), and 34 had an outcome, all of them
research-program word counts. So neither learner, nor the comparative LP, could say which family is
better at review. The largest caller is closer-core's judge: 838 runs on 184 issues in that window.
It is asked, for an issue whose PR merged while the post-merge verifier did not PASS, whether the
issue may close (`close`) or still needs `evidence`, a `repair` or a `followup`, and the closer acts
on the answer. The decision and the PR it was about were kept only in the closer's ledger row
(`<state>/targets/<repo>_<issue>_<pr>.json`, key `repo#issue@pr`, `judgement.result.run_id`), and
that row is dropped when the target completes, days before the merge's durability is judged
(`durability_sweep.GRACE_DAYS`). So no outcome could ever be written for these runs.

THE RULE.
1. `ingest` copies each ledger judgement into the Brain table `review_decisions` (one row per run,
   first record kept): the run id the closer stored, the decision it acted on, `subject_id`
   (`repo#issue`) and `review_of` (`repo#pr`), both from the ledger KEY. A row is taken only when
   its run exists in the Brain as a `review` run whose own `subject_id` names the same issue. It runs
   on every tick, because the ledger keeps only the latest judgement of a row.
2. `label` grades a `close` decision by the merge of the PR it judged, as the durability sweep
   judged it on that PR's own run rows (a keepalive run on `repo#pr`, or a run whose `pr_number`
   is that PR): `durable` is PASS, `broke_later` / `reverted` / `reopened` / `reworked` /
   `abandoned` is FAIL, both with that durability. A merge the sweep closed as `unjudgeable` gives
   the review run the same: durability `unjudgeable`, class `unjudgeable_merge`, excluded from
   learning. A merge still `pending` waits for the sweep (its own drain); no merged run row waits
   too, re-read every pass. Conflicting verdicts on one merge write nothing.
3. `evidence` and `repair` decisions are graded only when the lane CLOSED the issue on them (see
   CLOSED ON THE CLAIM below); any other one has no rule, counted under `awaiting_rule`.

ROUND RECORDS (2026-11-27, second unit). The ledger read lost 27 of the first 40 judge runs after
deploy (18 of 26 `close`): the closer replaces or drops the row before the hourly tick reads it. Both
lanes also append every judgement to their own `rounds.jsonl` (an item with the issue `target`, the
deciding `provider`, and for the closer the `pr`), which they never rewrite. `ingest_rounds` reads
those, every tick and from the start of the file, so history since 2026-11-01 is recovered too. The
run is the item's `judge.run_id` when the lane wrote one (both lanes from 2026-11-27); before that it
is the one `review` run the lane's judge made on that issue with that agent inside the round (after
the previous round's end, not after its own); two such runs are counted `ambiguous` and skipped.

THE OPENER JUDGE (same shape). It decides `start` / `park` / `done` for an issue before any work. A
`start` the round acted on (item action `start`) is graded by the merge of the PR the opener linked
to that issue (`pr` in its target row), with the same rule as a closer `close`. A judgement the round
did not act on (format-unfixed, no capacity, would-start ...) is skipped as `not_acted`; an acted
start with no linked PR yet waits (`no_pr_yet`, re-read every pass). This grades the start together
with the work that followed it: a durable merge says the issue was ready to start; it does not
separate the judge from the implementing agent.

LEVER 4 (2026-11-27). Two more decisions are graded, each by a GitHub fact, never by a check or by
another judge (one GraphQL batch per pass, only for decisions not yet final; no answer writes nothing
and is re-read next pass):
- closer `followup` claims the remainder is real, separable work. The lane writes the issue it filed
  into the round item that filed it (`followup`, and `route` when not `followup`). The run is that
  item's `judge.run_id`, or the one decision by the item's agent in the latest round that judged the
  same issue and PR, when it is a `followup` (else `followup_unattributed`). Graded by the filed
  issue: closed `NOT_PLANNED` / `DUPLICATE` is FAIL (durability `abandoned`); closed by merged PRs
  whose merges the sweep judged `durable` is PASS; open, closed with no merged PR, or a merge still
  pending wait; a filed merge that failed is not graded (that grades the implementer). A `[backlog]`
  route is parked by design and has no rule. A `followup` the lane never filed is counted
  `followup_not_acted` and written NO_OUTCOME_RULE `followup_not_filed`. It keeps no rule (measured
  2026-12-17, 637 decisions): most are calls on a still-open PR (an orphan "still wanted" 87, repairs
  exhausted 66, continuation 36, merge 25, PR final 28). Of all closer repair, evidence and followup
  calls made on an open PR, 756 PRs later closed unmerged, 355 merged durably and 12 broke. Merge-only
  grading would count only the PRs that merged, and those lean toward PASS. Grading by the issue's
  fate would credit this decision with work done on the issue later.
  Confound, stated: "an agent implemented it and it held" does not prove the remainder was needed.
- opener `done` (acted: `closed-done`) claims the issue was already delivered. A reopen at or after
  the close is FAIL (`reopened`); closed for the sweep's `GRACE_DAYS` with no reopen is PASS
  (`durable`); younger waits.
`park` and the model's raw answer before the host's downgrade have no rule. For `park`, measured on
2026-12-18 (83 parks on 55 issues, 2026-11-04..12-09): 19 were tried again, and 14 of those parks
had claimed a need (13 delivered durably, 1 FAIL). About 5 of the 13 were time waits with no
`recheck_days`, or had owner input in between, so a mechanical FAIL rule would be wrong about 40%
of the time. Since the 11-06 prompt fix and park triage: 41 parks, 3 tried again. The error a park
rule would catch is the one a `converge` revive corrects, and that is graded (PARK TRIAGE).
`repair` and `evidence` have one only where the lane closed on them (below).

FINISHING THE JOINS (2026-11-27, measured on a copy of the live Brain: 365 graded before, 448 after).
- A merge also counts from a run on the PR itself (target `repo#pr`, no `pr_number`: local
  delegates). 41 merged decisions had only such rows and waited as `no_merge_row` forever.
- A round with two or more same-agent runs (the lane re-judged after evidence or an unusable
  answer) takes the latest run whose own offload log answered the decision the round acted on
  (`answered`); all 155 `ambiguous` rounds resolved. A round no log answers stays `ambiguous`.
- A PR the sweep closed `abandoned` with nothing merged is final, not a wait. An opener `start` on
  it is graded by the issue's own fate with the follow-up rule (closed not planned FAIL, delivered
  by a durable merge PASS); a closer `close` on it is counted `pr_closed_unmerged`, no rule.

NO OUTCOME RULE (2026-12-16). A judge run no rule can ever grade had no outcome row, so every reader
of `outcomes` took it for one still waiting: on the live Brain, 1,830 of the 2,353 learned-routed runs
feedback-store's monitor row counted `open` were such runs (1,155 decisions of a kind with no rule,
277 `followup`s never filed and 34 routed to `[backlog]`, 133 `close`s on a PR that closed unmerged,
and 438 judge runs that left no recorded decision). `label` now writes each of them one row: no
verdict, durability `unjudgeable`, class `feedback.NO_OUTCOME_RULE`, which every learner excludes, the
reason in the note. The set is recomputed every pass and is the whole truth: a run that a rule or a
wait covers now loses its row (`no_rule_cleared`), so a rule added later still grades it, and a row is
never written over a verdict. A run with no recorded decision is taken only
`DECISION_RECORD_WINDOW_SECONDS` after it ran (every lane records its judgements in the round that
made them, and `ingest_rounds` reads every round every tick), and an acted opener `start` still waiting
for its PR is never taken. `label` prints `no_outcome_rule <N>` every pass, zero included.

EVERY SEAT, AND NO TEST (2026-12-16, follow-ups of #1879; measured on a copy of the live Brain).
- The hosted seat's judge runs reach this Brain by design (its journal is replayed here) under the
  runner's home, `offload:/home/runner/.codex/orchestrator/<lane>/scratch`. The no-decision rule read
  this machine's paths only, so 226 hosted judge runs with no recorded decision (closer 115, park
  triage 14, opener 89, collector 8, the last not a judge caller) waited as open forever. The rule now
  reads every seat's paths (`seat_callers`). The value chain and the judge seats still read this
  machine's runs only. Since 2026-12-17 a hosted pass's round records do reach this machine
  (`HOSTED_ROUNDS`, read by `_round_items`), so a hosted judge decision is recorded and graded;
  before that a hosted opener's decision could never be.
- A lane-judge run from a lane state no seat runs on is a dry run or a test that redirected the
  lane's state but not its Brain: 25 such runs (13 in feedback-store's `open`), from session dry
  runs and the closer's own tests. Each gets one row of class `feedback.NON_PRODUCTION_RUN`, at once
  and reconciled like the no-rule rows. The lanes stop new ones at the source: a lane run on a
  redirected state writes its Brain beside that state (closer_core.isolate_brain).
- A merge-graded decision on a PR no tracked run made (Deliverable-Render#195, a Renovate PR: 12
  `close` decisions, the only such PR in the fleet) can never be graded: the sweep judges a merge on
  the PR's run rows, and it has none. After `DECISION_RECORD_WINDOW_SECONDS` it is NO_OUTCOME_RULE,
  `no_tracked_run:<decision>`; a run row that appears later clears it.

CLOSED ON THE CLAIM (2026-12-17). `evidence` claims the work is done and the issue's own test commands
will show it; `repair` claims ONE focused PR on top of main finishes it. When the lane closes the issue
on that claim (round item `close-met` with `evidence` PASS: on the merge the judge saw for `evidence`,
on the repair PR for `repair`, "repaired by #N"), the decision is graded by THAT merge with the `close`
rule, from the sweep: durable PASS, a failed merge FAIL, pending waits (`closed_on_claim`). The
commands' PASS only selects the decisions the lane closed on; the grade is the merge's durability,
never the check. On the live rounds (2026-12-17) that is about 64 `evidence` and 21 `repair` closes,
of 882 and 1,579 decisions; the rest (an `evidence` never run because the PR was out of scope, a
repair PR never opened or never proven, a strong judge's later decision) stay NO_OUTCOME_RULE,
`not_closed_on:<decision>`, cleared when a later close covers them.

PARK TRIAGE (owner decision 2026-12-17). closer-core's park triage (owner decision 2026-11-11) gives every
parked issue one cause; for an `evidence` wait it may run the evidence collector, and for a host wait the host
runner. All three pick their agent from the graded review weights this module feeds, and until now gave none back.
Their answers are the round items `triage:<cause>`, `collect:<verdict>` and `host:<verdict>` (phase
`park-triage`), joined to their run by `park_triage_decisions`.
- A closing claim, `triage:obsolete` (closed as not planned) or a collector's or host runner's `all_met` (closed as
  completed, "reopen if a criterion was misread"), is graded as an opener `done` is: reopened FAIL, closed for the
  sweep's `GRACE_DAYS` PASS, younger waits. On the live rounds (2026-12-17): 18 `obsolete` closes, 16 held past 7
  days with no reopen; 1 collector close; 0 host closes. Stated weakness: a missing reopen is weak evidence,
  since nobody re-reads an issue closed as not planned.
- `triage:converge` (revive with a changed input) is graded as a filed follow-up is, by the issue's delivery from
  the revive round (`round_ts`). Closing PRs merged at or after that round and judged durable by the sweep yield
  PASS, closed not planned or duplicate yields FAIL, and open waits. Closed
  completed with no merged PR, a merge that did not hold, or a merge no tracked run made is NO_OUTCOME_RULE
  (`converge_*`), written after the GitHub read and final once written. Confound, stated (as for the opener's
  `start`): it grades the judge together with the agent that did the work. 59 decisions on 39 issues.
- Every other answer has no fact that could grade it, and is NO_OUTCOME_RULE with its reason: a wait or an owner
  question (`park_triage_cause:<cause>`, 78 decisions), a collector's or host runner's `not_met` / `cannot`
  (`collect_answer`, `host_answer`), an unreadable answer (`collect_unusable`), and a collector or host run that
  no round item names, past the decision window (`park_no_round_item`).
On a copy of the live Brain the first pass graded 47 (obsolete 16 PASS; converge 22 PASS, 8 FAIL, 1 unjudgeable
merge), left 5 waiting, and moved about 26 collector, host and triage runs out of `open`. `label` prints
`park_line` every pass, zero included. closer-core names each item's run (`run_id`) from 2026-12-17; older items
are paired with the round's runs on the same subject from the last.

The label is the durability sweep's or GitHub's issue state, never a green check (CLAUDE.md §2). This module writes only
outcome rows it owns (notes start with `NOTE_PREFIX`) and never touches another writer's row.
Kill switch: `ORCH_DISABLE_STEPS=review-outcomes`. Rollback: `restore` deletes the outcome rows
this module wrote; `review_decisions` is additive.

CLI:
  python3 src/review_outcomes.py run [--json]       ingest + label (the tick's step)
  python3 src/review_outcomes.py probe [--since TS] the value chain, one line per graded rule
  (`rule <lane> <decision>: decisions N, graded N`), and the pass number (closer runs after PASS_SINCE)
  python3 src/review_outcomes.py restore [--no-rule-only]  delete this module's outcome rows
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import feedback

PRODUCER = "closer-core.judge"
OPENER = "opener-core.judge"
NOTE_PREFIX = "review outcome (closer-judge): "
OPENER_NOTE_PREFIX = "review outcome (opener-judge): "
NOTE_PREFIXES = {PRODUCER: NOTE_PREFIX, OPENER: OPENER_NOTE_PREFIX}
DECISIONS = frozenset({"close", "evidence", "repair", "followup"})
GRADED_DECISIONS = frozenset({"close", "followup"})
OPENER_DECISIONS = frozenset({"start", "park", "done"})
GRADED = {PRODUCER: GRADED_DECISIONS, OPENER: frozenset({"start", "done"})}
# Decisions graded by the durability the sweep gave the merge in `review_of` (the first rule).
MERGE_GRADED = {PRODUCER: frozenset({"close"}), OPENER: frozenset({"start"})}
# Closer decisions graded only when the lane CLOSED the issue on them (`closed_on_claim`), by the
# merge that close relied on, with the `close` rule. Any other one has no rule.
CLAIM_GRADED = frozenset({"evidence", "repair"})
# Park triage (closer-core `park_triage.py`, owner decision 2026-11-11) and its two evidence judges, graded by owner
# decision 2026-12-17 (see PARK TRIAGE in the module docstring). Each round item is `<kind>:<answer>`; the run it
# came from carries the subject `<prefix><repo>#<n>` and runs in the seat's `scratch/<dir>`.
PARK_KINDS = {
    "triage": ("park-triage:", "triage"),
    "collect": ("evidence-collect:", "collect"),
    "host": ("host-run:", "host-run/"),
}
PARK_CLOSING = frozenset(
    {"triage:obsolete", "collect:all_met", "host:all_met"}
)  # graded by a reopen
PARK_DELIVERY = frozenset({"triage:converge"})  # graded by the issue's delivery after the revive
PARK_UNUSABLE = frozenset({"unparsed", "incomplete", "error"})
# A `converge` no-rule reason that only a GitHub read can give; once written it is final and carried as is.
PARK_GH_NO_RULE = (
    "converge_closed_without_merge",
    "converge_merge_failed",
    "converge_no_tracked_run",
)
# The hosted seat's round records, appended beside each lane's own (lane_state.py HOSTED_ROUNDS).
HOSTED_ROUNDS = "rounds-hosted.jsonl"
# GitHub's close reasons that say the filed follow-up was not work worth doing.
NOT_DONE_REASONS = frozenset({"NOT_PLANNED", "DUPLICATE"})
GH_BATCH = 40
# The round action that means the opener acted on the decision; any other is `not_acted`.
OPENER_ACTED = {"start": "start", "park": "park", "done": "closed-done"}
TARGET_RE = re.compile(r"^(?P<repo>[\w.-]+/[\w.-]+)#(?P<issue>\d+)$")
FAILED_MERGES = frozenset({"broke_later", "reverted", "reopened", "reworked", "abandoned"})
FINAL_MERGES = FAILED_MERGES | {"durable"}
KEY_RE = re.compile(r"^(?P<repo>[\w.-]+/[\w.-]+)#(?P<issue>\d+)@(?P<pr>\d+)$")
# The pass number (P3 part B): this many graded outcomes on closer-judge runs made after deploy.
PASS_OUTCOMES = 100
# Deploy of the first unit (2026-11-27T06:10:38Z, the first decision recorded): the pass number
# counts closer-judge runs made at or after it.
PASS_SINCE = 1795759838


# The capability's value chain (value_chain_monitor row `review-outcomes`, 2026-11-28). The grades
# are acted on when a lane judge is picked from the learned weights that carry them: the weekly
# relearn folds them into the `review` bucket, and roles.route_role reads that bucket for the
# adjudicator (roles.ROLE_WEIGHTS_FROM_ROUTE_AS). The judge run records the bucket and the chosen
# agent's observations in routing_metadata.route_decision.
CAPABILITY_ID = "review-outcomes"
ROUTE_BUCKET = "review"
# Build pass number (2026-11-28): this many lane-judge picks drawn from weights that carry grades.
ACTED_PASS = 20

# A lane-judge run that left no recorded decision is taken as having none (NO_OUTCOME_RULE) only this
# long after it ran. Each lane writes its judgements into the round that made them (a round is at
# most an hour: `ingest_rounds` attributes a run-id-less item to runs of the hour before it), and
# `ingest_rounds` reads every round every tick, so a decision that will ever be recorded is recorded
# well inside a day. One recorded later still wins: the next pass clears the row.
DECISION_RECORD_WINDOW_SECONDS = 86400


# What the lanes did with an answer (value_chain_monitor's `offload` row, owner decision 2026-12-25).
# A closer round item carries the run it judged from (`judge.run_id`, or `run_id`) and the action it
# took; these are the actions that change something. `judge`, `wait-unmerged` and `deferred` do not.
CLOSER_ACTS = frozenset(
    {
        "close-met",
        "merge",
        "repair-dispatch",
        "repair-merge",
        "pr-final",
        "followup",
        "orphan-close",
    }
)
CLOSED_ON_JUDGEMENT = "close-met"


def lane_use(con, since: int, now: int) -> dict | None:
    """What the closer and opener did with offloaded answers in [since, now]; None when no lane round
    is readable. `acted_on`: distinct offload runs a lane acted on. `closures`: every close the closer
    made on an offloaded judgement (`target`, `run_id`, `agent`, `ts`), first recorded first, so an
    issue closed, reopened and closed again keeps the judgement the reopen overturned."""
    agents = {
        str(run_id): str(agent)
        for run_id, agent in con.execute(
            "SELECT run_id, agent FROM runs WHERE mode='offload' AND ts BETWEEN ? AND ?",
            (since, now),
        )
    }
    acted: set[str] = set()
    closures: dict[tuple[str, str], dict] = {}
    read = False
    for state, acts in (
        (closer_state(), CLOSER_ACTS),
        (opener_state(), frozenset(OPENER_ACTED.values())),
    ):
        lines, _ = _read_round_lines(state)
        counts: Counter = Counter()
        for ts, _previous, item in _round_items(state, counts, judged_only=False, lines=lines):
            judge = item.get("judge") if isinstance(item.get("judge"), dict) else {}
            run_id = str(judge.get("run_id") or item.get("run_id") or "")
            if item.get("action") not in acts or run_id not in agents or not since <= ts <= now:
                continue
            if item.get("dry_run"):
                continue
            acted.add(run_id)
            target = str(item.get("target") or "")
            if item["action"] == CLOSED_ON_JUDGEMENT and TARGET_RE.match(target):
                closures.setdefault(
                    (target, run_id),
                    {"target": target, "run_id": run_id, "agent": agents[run_id], "ts": ts},
                )
        read = read or counts["round_unreadable"] < len(lines)
    return {"acted_on": len(acted), "closures": list(closures.values())} if read else None


def reopened_since(closures: list[dict], *, gh=None) -> list[dict]:
    """Each closure with `reopened`: True, False, or None when GitHub did not answer about it.

    A round's time is written after its closes, so a reopen counts from the last close at or before it,
    and only up to the issue's next closure here: one reopen overturns one judgement."""
    fates = issue_fates([c["target"] for c in closures], _gh=gh)
    later: dict[str, int] = {}
    out = []
    for closure in sorted(closures, key=lambda c: c["ts"], reverse=True):
        target, ts = closure["target"], closure["ts"]
        until = later.get(target)
        later[target] = ts
        issue = fates.get(target)
        reopened: bool | None = None
        if issue:
            events = [
                (n.get("__typename"), _gh_ts(n.get("createdAt")))
                for n in issue["timelineItems"]["nodes"]
                if n
            ]
            closes = [at for kind, at in events if kind == "ClosedEvent" and at is not None]
            anchor = max((at for at in closes if at <= ts), default=ts)
            reopened = any(
                kind == "ReopenedEvent"
                and at is not None
                and at >= anchor
                and (until is None or at < until)
                for kind, at in events
            )
        out.append({**closure, "reopened": reopened})
    return out[::-1]


def graded_weights_since(con) -> int | None:
    """When the learned weights first carried the grades: the first relearn written after
    PASS_SINCE. Every grade was written after PASS_SINCE and the relearn window covers it, so that
    version and every later one count them. None until the weekly relearn has run once."""
    row = con.execute("SELECT MIN(ts) FROM route_weights WHERE ts > ?", (PASS_SINCE,)).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _drawn_from_grades(raw, ts: int, weights_since: int | None) -> bool:
    if weights_since is None or ts < weights_since:
        return False
    try:
        decision = (json.loads(raw) if isinstance(raw, str) else raw or {}).get("route_decision")
    except (ValueError, TypeError, AttributeError):
        return False
    return (
        isinstance(decision, dict)
        and decision.get("learned_bucket") == ROUTE_BUCKET
        and int(decision.get("learned_n_obs") or 0) > 0
    )


def value_chain(con, since: int, now: int) -> dict:
    """The value chain over lane-judge runs in [since, now], from the Brain alone.

    demand: lane-judge runs (closer and opener judges' offloads). invocation: those with a recorded
    decision. usable: those graded PASS/FAIL. acted_on: judge picks drawn from the graded weights
    (bucket `review`, chosen agent with observations, after the first relearn that carried grades).
    outcome: acted-on runs graded since, success: PASS. Set beside outcome: excluded (graded into an
    excluded class), awaiting the sweep (a graded decision kind not labelled yet) and ungraded (no
    decision, or a decision with no outcome rule)."""
    callers = (_caller(closer_state()), _caller(opener_state()))
    prefixes = tuple(NOTE_PREFIXES.values())
    weights_since = graded_weights_since(con)
    n: Counter[str] = Counter()
    for ts, producer, decision, notes, verdict, meta, fclass in con.execute(
        "SELECT r.ts, d.producer, d.decision, o.notes, o.adjudicated_verdict, r.routing_metadata, "
        "o.failure_class "
        "FROM runs r LEFT JOIN review_decisions d ON d.run_id=r.run_id "
        "LEFT JOIN outcomes o ON o.run_id=r.run_id "
        "WHERE r.task_type='review' AND r.target IN (?,?) AND r.ts BETWEEN ? AND ?",
        (*callers, since, now),
    ):
        n["demand"] += 1
        n["invocation_count"] += decision is not None
        # A NO_OUTCOME_RULE row is the module saying "no rule grades this": still ungraded here.
        ours = str(notes or "").startswith(prefixes) and fclass != feedback.NO_OUTCOME_RULE
        graded = ours and bool(verdict)
        n["usable"] += graded
        if not _drawn_from_grades(meta, int(ts), weights_since):
            continue
        n["acted_on"] += 1
        if graded:
            n["outcome"] += 1
            n["outcome_success"] += verdict == "PASS"
        elif ours:
            n["outcome_excluded"] += 1
        elif decision in GRADED.get(producer, ()):
            n["outcome_awaiting_sweep"] += 1
        else:
            n["outcome_ungraded"] += 1
    fields = (
        "demand",
        "invocation_count",
        "usable",
        "acted_on",
        "outcome",
        "outcome_success",
        "outcome_excluded",
        "outcome_awaiting_sweep",
        "outcome_ungraded",
    )
    return {
        **{f: n[f] for f in fields},
        "outcome_open": 0,
        "outcome_no_merge": 0,
        "graded_weights_since": weights_since,
    }


def acted_pass(con, now: int) -> dict:
    """Build pass number: lane-judge picks drawn from graded weights since they first carried them."""
    since = graded_weights_since(con)
    value = 0 if since is None else value_chain(con, since, now)["acted_on"]
    return {
        "measure": "lane-judge picks drawn from graded review weights",
        "value": value,
        "pass_at": ACTED_PASS,
        "passed": value >= ACTED_PASS,
        "since": since,
    }


# Judge seats from the graded record (owner, 2026-11-28). Cursor joined the adjudicator role on
# probation: its own lane-judge record demotes it to last choice, then removes it, when it judges
# worse than its peers. Muse earns a review rung (muse_ladder) from its graded lane-judge record and,
# until it has, gets a small weekly floor of low-stakes judge calls so that record can form at all.
# Every bar reads the same JUDGE_WINDOW_DAYS window, so a demotion drains as its evidence ages out.
JUDGE_WINDOW_DAYS = 90
JUDGE_PEERS = ("gemini", "codex", "claude")
CURSOR = "cursor"
CURSOR_MIN_RUNS = 10  # usable-answer bar needs this many judge runs
CURSOR_MIN_USABLE = 0.5
CURSOR_LAST_MIN_GRADED = 10
CURSOR_LAST_MIN_FAIL = 3
CURSOR_LAST_RATIO = 3.0  # x the peers' pooled FAIL rate
CURSOR_REMOVE_MIN_GRADED = 20
CURSOR_REMOVE_RATE = 0.25
CURSOR_REMOVE_RATIO = 4.0
CURSOR_VERDICT_GRADED = 20  # pass number: a graded record big enough to keep or demote on
MUSE = "muse"
MUSE_RUNG_MIN_GRADED = 5
MUSE_RUNG_MIN_PASS = 0.80
MUSE_FLOOR_PER_WEEK = 7
SEATS_CACHE_SECONDS = 300
_SEATS_CACHE: dict[str, tuple[float, dict]] = {}


def judge_records(con, now: int) -> dict[str, dict]:
    """Per agent, lane-judge runs in the window: runs, runs_7d, usable (a decision recorded),
    graded (PASS/FAIL by this module), fail, fail_ts (when each graded FAIL run was made)."""
    callers = (_caller(closer_state()), _caller(opener_state()))
    prefixes = tuple(NOTE_PREFIXES.values())
    out: dict[str, dict] = defaultdict(
        lambda: {"runs": 0, "runs_7d": 0, "usable": 0, "graded": 0, "fail": 0, "fail_ts": []}
    )
    for agent, ts, decided, notes, verdict in con.execute(
        "SELECT r.agent, r.ts, d.run_id IS NOT NULL, o.notes, o.adjudicated_verdict FROM runs r "
        "LEFT JOIN review_decisions d ON d.run_id=r.run_id LEFT JOIN outcomes o ON o.run_id=r.run_id "
        "WHERE r.task_type='review' AND r.target IN (?,?) AND r.ts>=?",
        (*callers, now - JUDGE_WINDOW_DAYS * 86400),
    ):
        row = out[str(agent)]
        row["runs"] += 1
        row["runs_7d"] += int(ts) >= now - 7 * 86400
        row["usable"] += bool(decided)
        if str(notes or "").startswith(prefixes) and verdict:
            row["graded"] += 1
            if verdict == "FAIL":
                row["fail"] += 1
                row["fail_ts"].append(int(ts))
    return dict(out)


def _rate(num: int, den: int) -> float | None:
    return num / den if den else None


def cursor_seat(records: dict[str, dict], now: int) -> dict:
    """eligible | last_choice | removed, with the numbers and what would clear it."""
    blank = {"runs": 0, "runs_7d": 0, "usable": 0, "graded": 0, "fail": 0, "fail_ts": []}
    c = records.get(CURSOR, blank)
    peer_graded = sum(records.get(a, blank)["graded"] for a in JUDGE_PEERS)
    peer_fail = sum(records.get(a, blank)["fail"] for a in JUDGE_PEERS)
    peer_rate = _rate(peer_fail, peer_graded)
    rate = _rate(c["fail"], c["graded"])
    usable = _rate(c["usable"], c["runs"])
    state, why = "eligible", "below every demotion bar"
    if (
        peer_rate is not None
        and rate is not None
        and c["graded"] >= CURSOR_REMOVE_MIN_GRADED
        and rate >= max(CURSOR_REMOVE_RATE, CURSOR_REMOVE_RATIO * peer_rate)
    ):
        state, why = "removed", f"FAIL {rate:.0%} on {c['graded']} graded vs peers {peer_rate:.0%}"
    elif usable is not None and c["runs"] >= CURSOR_MIN_RUNS and usable < CURSOR_MIN_USABLE:
        state, why = "last_choice", f"usable answers {usable:.0%} of {c['runs']} runs"
    elif (
        peer_rate is not None
        and rate is not None
        and c["graded"] >= CURSOR_LAST_MIN_GRADED
        and c["fail"] >= CURSOR_LAST_MIN_FAIL
        and rate >= CURSOR_LAST_RATIO * peer_rate
    ):
        state, why = (
            "last_choice",
            f"FAIL {rate:.0%} on {c['graded']} graded vs peers {peer_rate:.0%}",
        )
    # The drain: every bar reads the window, so a demotion clears as its evidence ages out.
    clears = (
        None
        if state == "eligible" or not c["fail_ts"]
        else min(c["fail_ts"]) + JUDGE_WINDOW_DAYS * 86400
    )
    return {
        "state": state,
        "why": why,
        "runs": c["runs"],
        "usable": c["usable"],
        "graded": c["graded"],
        "fail": c["fail"],
        "rate": rate,
        "peer_rate": peer_rate,
        "first_fail_ages_out": clears,
    }


def muse_seat(records: dict[str, dict]) -> dict:
    """The review rung (lifted once graded >= 5 at >= 80% PASS) and the weekly low-stakes floor."""
    blank = {"runs": 0, "runs_7d": 0, "usable": 0, "graded": 0, "fail": 0, "fail_ts": []}
    m = records.get(MUSE, blank)
    pass_rate = _rate(m["graded"] - m["fail"], m["graded"])
    lifted = m["graded"] >= MUSE_RUNG_MIN_GRADED and (pass_rate or 0) >= MUSE_RUNG_MIN_PASS
    return {
        "lifted": lifted,
        "graded": m["graded"],
        "pass_rate": pass_rate,
        "runs_7d": m["runs_7d"],
        "floor_due": not lifted and m["runs_7d"] < MUSE_FLOOR_PER_WEEK,
    }


def judge_seats(now: int | None = None, *, fresh: bool = False) -> dict:
    """Both seats from the Brain, read-only, cached briefly. An unreadable Brain leaves cursor
    eligible and muse late with no floor (`state: unmeasured`)."""
    now = int(time.time()) if now is None else now
    key = str(Path(feedback.DB_PATH).expanduser().resolve())
    hit = _SEATS_CACHE.get(key)
    if not fresh and hit and time.time() - hit[0] < SEATS_CACHE_SECONDS:
        return hit[1]
    try:
        c = _db_ro()
        try:
            records = judge_records(c, now)
        finally:
            c.close()
    except Exception as exc:  # noqa: BLE001 - routing must not stop on an unreadable Brain
        out: dict[str, Any] = {
            "state": "unmeasured",
            "reason": f"Brain unreadable ({exc})",
            "cursor": {
                "state": "eligible",
                "why": "unmeasured",
                "runs": 0,
                "usable": 0,
                "graded": 0,
                "fail": 0,
                "rate": None,
                "peer_rate": None,
                "first_fail_ages_out": None,
            },
            "muse": {
                "lifted": False,
                "graded": 0,
                "pass_rate": None,
                "runs_7d": 0,
                "floor_due": False,
            },
        }
        _SEATS_CACHE[key] = (time.time(), out)
        return out
    out = {
        "state": "measured",
        "reason": None,
        "cursor": cursor_seat(records, now),
        "muse": muse_seat(records),
    }
    _SEATS_CACHE[key] = (time.time(), out)
    return out


def seats_line(seats: dict) -> str:
    def pct(x):
        return "-" if x is None else f"{x:.0%}"

    c, m = seats["cursor"], seats["muse"]
    clears = (
        ""
        if not c.get("first_fail_ages_out")
        else "; clears as FAILs age out, first "
        + time.strftime("%Y-%m-%d", time.gmtime(c["first_fail_ages_out"]))
    )
    return (
        f"judge seats ({seats['state']}): cursor {c['state']} ({c['why']}; runs {c['runs']}, "
        f"usable {c['usable']}, graded {c['graded']} / {CURSOR_VERDICT_GRADED}, FAIL {c['fail']} = "
        f"{pct(c['rate'])} vs peers {pct(c['peer_rate'])}{clears}); muse review rung "
        f"{'lifted' if m['lifted'] else 'late'} (graded {m['graded']} / {MUSE_RUNG_MIN_GRADED}, PASS "
        f"{pct(m['pass_rate'])}), floor {m['runs_7d']} / {MUSE_FLOOR_PER_WEEK} this week"
        + (" (due)" if m["floor_due"] else "")
    )


def closer_state() -> Path:
    return Path(
        os.environ.get("CLOSER_CORE_STATE", Path.home() / ".codex" / "orchestrator" / "closer-core")
    )


def opener_state() -> Path:
    return Path(
        os.environ.get("OPENER_CORE_STATE", Path.home() / ".codex" / "orchestrator" / "opener-core")
    )


def _caller(state: Path) -> str:
    """`runs.target` of a lane judge's offload (dispatcher: `offload:<cwd>`)."""
    return "offload:" + str(state / "scratch")


# The hosted controller seat (`.github/workflows/lane-seat.yml`) runs the same lanes on a GitHub runner,
# with the lane states at their default paths under the runner's home, and its apply passes journal
# their Brain writes for the Mac to replay (ARCHITECTURE.md, "Hosted seat"). So a hosted judge run
# reaches this Brain by design, as `offload:/home/runner/.codex/orchestrator/<lane>/scratch`. Until
# 2026-12-16 the callers below were built from this machine's home only, and 226 hosted judge runs
# with no recorded decision waited as open forever (14 of them park triage).
HOSTED_SEAT_HOME = Path("/home/runner")


def seat_states(state: Path) -> tuple[Path, ...]:
    """The lane state `state` as every production seat holds it: here, and the hosted seat's same
    path under its home. A state outside this machine's home (a test's) has no hosted twin."""
    out = [state]
    try:
        out.append(HOSTED_SEAT_HOME / state.relative_to(Path.home()))
    except ValueError:
        pass
    return tuple(dict.fromkeys(out))


# The shapes of a lane judge's offload target, from any lane state: the judges and park triage, and
# park triage run by hand into a directory beside the seat's own (`scratch/triage-dry`,
# `scratch/triage-manual-<n>`: 24 runs on 2026-11-11 in the production state, which no lane writes).
LANE_JUDGE_TARGET_GLOBS = (
    "offload:*/scratch",
    "offload:*/scratch/triage",
    "offload:*/scratch/triage-*",
)


# The ledger slots that hold a routed judgement. closer-core keeps an orphan PR's verdict in its own slot since
# 2026-12-05 (it shared "judgement" with the stalled-PR final call, and the two overwrote each other every round).
LEDGER_JUDGEMENT_SLOTS = ("judgement", "orphan_judgement")


def _ledger_judgements(state: Path):
    """(path, key, judgement) for every routed judgement a closer ledger row stores."""
    for path in sorted((state / "targets").glob("*.json")):
        try:
            row = json.loads(path.read_text())
        except (OSError, ValueError):
            yield path, None, None
            continue
        if not isinstance(row, dict):
            continue
        for slot in LEDGER_JUDGEMENT_SLOTS:
            judgement = row.get(slot)
            if isinstance(judgement, dict) and isinstance(judgement.get("result"), dict):
                yield path, row.get("key"), judgement


def ingest(state: Path | None = None, *, now: int | None = None) -> Counter:
    """Copy each ledger judgement with a Brain run id into `review_decisions`."""
    state = state or closer_state()
    now = int(time.time()) if now is None else int(now)
    counts: Counter = Counter()
    judgements = list(_ledger_judgements(state))
    with feedback._conn() as c:
        for _path, key, judgement in judgements:
            if judgement is None:
                counts["unreadable"] += 1
                continue
            result = judgement["result"]
            run_id = result.get("run_id")
            if not run_id:
                counts["no_run_id"] += 1  # CLI fallback: no Brain run to grade
                continue
            match = KEY_RE.match(str(key or ""))
            decision = result.get("decision")
            if not match or decision not in DECISIONS:
                counts["malformed"] += 1
                continue
            subject = f"{match['repo']}#{match['issue']}"
            run = c.execute(
                "SELECT task_type, json_extract(routing_metadata,'$.subject_id') FROM runs WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if not run:
                counts["unknown_run"] += 1
                continue
            if run[0] != "review" or str(run[1] or "").lower() != subject.lower():
                counts["subject_mismatch"] += 1
                continue
            cur = c.execute(
                "INSERT OR IGNORE INTO review_decisions "
                "(run_id, producer, subject_id, review_of, decision, judged_ts, recorded_ts) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    run_id,
                    PRODUCER,
                    subject,
                    f"{match['repo']}#{match['pr']}",
                    decision,
                    int(judgement["at"]) if isinstance(judgement.get("at"), (int, float)) else None,
                    now,
                ),
            )
            counts["recorded" if cur.rowcount else "known"] += 1
    return counts


def _round_ts(value) -> int | None:
    try:
        return calendar.timegm(time.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError, OverflowError):
        return None


def _read_round_lines(state: Path) -> tuple[list[str], Counter]:
    """Lane round file bodies already in memory, and counts from reading them."""
    counts: Counter = Counter()
    try:
        lines = (state / "rounds.jsonl").read_text().splitlines()
    except OSError:
        counts["rounds_missing"] += 1
        return [], counts
    try:
        hosted = (state / HOSTED_ROUNDS).read_text().splitlines()
    except OSError:
        hosted = []  # no hosted pass has run since the seat began carrying them: nothing missing
    if hosted:
        counts["hosted_round_lines"] += len(hosted)
        lines += hosted
    return lines, counts


def _round_items(
    state: Path, counts: Counter, *, judged_only: bool = True, lines: list[str] | None = None
):
    """(round_ts, previous_round_ts, item) for every judged item in `<state>/rounds.jsonl` and the
    hosted seat's `<state>/rounds-hosted.jsonl` (every item with `judged_only=False`), in time order.

    The hosted seat's rounds reach this machine through the lanes' state branch (lane_state.py
    `replay_hosted_rounds`, 2026-12-17), appended beside the lane's own file, which is never touched;
    seats run one pass at a time, so the two files interleave by round time. Before that, a hosted
    round's judgements never arrived, so a hosted opener's decisions could never be recorded."""
    if lines is None:
        lines, more = _read_round_lines(state)
        counts.update(more)
        if not lines:
            return
    rounds = []
    for line in lines:
        try:
            rnd = json.loads(line)
        except ValueError:
            counts["round_unreadable"] += 1
            continue
        ts = _round_ts(rnd.get("ts")) if isinstance(rnd, dict) else None
        if ts is None:
            counts["round_unreadable"] += 1
            continue
        items = rnd.get("items")
        rounds.append(
            (
                ts,
                (
                    [
                        i
                        for i in items
                        if isinstance(i, dict)
                        and (not judged_only or isinstance(i.get("judge"), dict))
                    ]
                    if isinstance(items, list)
                    else []
                ),
            )
        )
    rounds.sort(key=lambda r: r[0])
    previous = None
    for ts, items in rounds:
        for item in items:
            yield ts, previous, item
        previous = ts


def _judge_runs(c, state: Path) -> dict:
    """{(subject lower, agent): [(ts, run_id)]} for the lane judge's review runs."""
    out: dict = defaultdict(list)
    for run_id, agent, ts, subject in c.execute(
        "SELECT run_id, agent, ts, json_extract(routing_metadata,'$.subject_id') FROM runs "
        "WHERE task_type='review' AND target=?",
        (_caller(state),),
    ):
        if subject:
            out[(str(subject).lower(), agent)].append((ts, run_id))
    return out


def _log_dir() -> Path:
    import dispatcher  # the one definition of where offload logs live

    return dispatcher.DISPATCH_LOG_DIR


_OBJECT_START = re.compile(r"^[ \t]*\{", re.M)


def _answers(text: str, decisions) -> list[str]:
    """Every decision named by a JSON object that opens a line of `text`, in order. An answer may
    be pretty-printed over many lines; codex prints it inside an `agent_message` event."""
    found: list[str] = []
    decoder = json.JSONDecoder()
    for start in _OBJECT_START.finditer(text):
        try:
            obj, _end = decoder.raw_decode(text, start.end() - 1)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        item = obj.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message":
            found += _answers(str(item.get("text") or ""), decisions)
        elif obj.get("decision") in decisions:
            found.append(str(obj["decision"]))
    return found


def answered(run_id: str, decisions) -> str | None:
    """The decision a judge run answered, read from its own offload log (its last answer), or None."""
    parts = str(run_id).split(":")
    if len(parts) != 3 or parts[0] != "offload":
        return None
    try:
        text = (_log_dir() / f"offload.{parts[1]}.{parts[2]}.log").read_text(errors="replace")
    except OSError:
        return None
    said = _answers(text, decisions)
    return said[-1] if said else None


def _opener_pr(state: Path, target: str) -> int | None:
    path = state / "targets" / (re.sub(r"[^a-z0-9]+", "_", target.lower()) + ".json")
    try:
        row = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(row, dict) or str(row.get("target", "")).lower() != target.lower():
        return None
    pr = row.get("pr") or row.get("invite_pr")
    if isinstance(pr, int):
        return pr
    return int(pr) if isinstance(pr, str) and pr.isdigit() else None


def ingest_rounds(producer: str, state: Path | None = None, *, now: int | None = None) -> Counter:
    """Copy every judgement in a lane's round records into `review_decisions`."""
    opener = producer == OPENER
    state = state or (opener_state() if opener else closer_state())
    now = int(time.time()) if now is None else int(now)
    decisions = OPENER_DECISIONS if opener else DECISIONS
    counts: Counter = Counter()
    with feedback._conn() as c:
        runs = _judge_runs(c, state)
        for round_ts, previous, item in _round_items(state, counts):
            judge = item["judge"]
            decision = judge.get("decision")
            match = TARGET_RE.match(str(item.get("target") or ""))
            if not match or decision not in decisions:
                counts["malformed"] += 1
                continue
            subject = item["target"]
            if opener:
                if item.get("action") != OPENER_ACTED[decision]:
                    counts["not_acted"] += 1
                    continue
                pr = _opener_pr(state, subject) if decision == "start" else None
                if decision == "start" and pr is None:
                    counts["no_pr_yet"] += 1  # the opener links the PR later; re-read every pass
                    continue
            else:
                pr = item.get("pr")
                if not (isinstance(pr, int) or str(pr).isdigit()):
                    counts["malformed"] += 1
                    continue
            run_id = judge.get("run_id")
            if run_id:
                run = c.execute(
                    "SELECT task_type, json_extract(routing_metadata,'$.subject_id') FROM runs WHERE run_id=?",
                    (run_id,),
                ).fetchone()
                if not run:
                    counts["unknown_run"] += 1
                    continue
                if run[0] != "review" or str(run[1] or "").lower() != subject.lower():
                    counts["subject_mismatch"] += 1
                    continue
            else:
                low = previous if previous is not None else round_ts - 3600
                found = [
                    rid
                    for ts, rid in sorted(runs.get((subject.lower(), judge.get("provider")), []))
                    if low <= ts <= round_ts
                ]
                if len(found) > 1:
                    # Two or more runs in one round: the lane re-judged (after collecting evidence,
                    # or after an unusable answer) and acted on the LAST usable answer. Take the
                    # latest run whose own log answered the decision the round acted on. A round
                    # already resolved on an earlier pass is not re-read.
                    done = {
                        rid
                        for (rid,) in c.execute(
                            "SELECT run_id FROM review_decisions WHERE producer=? AND subject_id=? "
                            "AND judged_ts=? AND decision=?",
                            (producer, subject, round_ts, decision),
                        )
                    }
                    said = [rid for rid in found if rid in done] or [
                        rid for rid in found if answered(rid, decisions) == decision
                    ]
                    if said:
                        counts["resolved_by_log"] += 1
                        found = said[-1:]
                if len(found) != 1:
                    counts["ambiguous" if found else "no_run"] += 1
                    continue
                run_id = found[0]
            cur = c.execute(
                "INSERT OR IGNORE INTO review_decisions "
                "(run_id, producer, subject_id, review_of, decision, judged_ts, recorded_ts) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    run_id,
                    producer,
                    subject,
                    f"{match['repo']}#{pr}" if pr is not None else "",
                    decision,
                    round_ts,
                    now,
                ),
            )
            counts["recorded" if cur.rowcount else "known"] += 1
    return counts


# The work runs on a PR, as the sweep's rows name them: a run whose pr_number is the PR (target the
# PR or its issue), or a run on the PR itself (a local delegate or keepalive continuing on its
# branch) that names the PR in its target and leaves pr_number empty. 2026-11-27: 41 merged
# decisions had only the second kind and waited forever as `no_merge_row`. A target naming the
# ISSUE with no pr_number is not taken: which PR it worked on is not on the row.
_PR_RUNS = (
    "COALESCE(r.task_type,'')!='review' AND ((r.pr_number=? AND lower(r.target) IN (?,?)) "
    "OR (r.pr_number IS NULL AND lower(r.target)=?))"
)


def _pr_run_args(subject_id: str, review_of: str) -> tuple:
    repo, pr = review_of.rsplit("#", 1)
    issue = subject_id.rsplit("#", 1)[1]
    return (int(pr), f"{repo.lower()}#{pr}", f"{repo.lower()}#{issue}", f"{repo.lower()}#{pr}")


def has_pr_run(c, subject_id: str, review_of: str) -> bool:
    """True when a tracked run made or carried the PR `review_of`, or worked on its issue (a local
    delegate's row names the issue and may get its PR later): the rows the sweep judges a merge on.
    A PR no tracked run made (a bot's, a hand-made one) on an issue no run worked has none."""
    repo, issue = subject_id.rsplit("#", 1)
    return bool(
        c.execute(
            "SELECT 1 FROM runs r WHERE (" + _PR_RUNS + ") OR (COALESCE(r.task_type,'')!='review' "
            "AND lower(r.target)=?) LIMIT 1",
            (*_pr_run_args(subject_id, review_of), f"{repo.lower()}#{issue}"),
        ).fetchone()
    )


def closed_unmerged(c, subject_id: str, review_of: str) -> bool:
    """True when the sweep closed the PR's work as `abandoned` with nothing merged: a final state."""
    return bool(
        c.execute(
            "SELECT 1 FROM runs r JOIN outcomes o ON o.run_id=r.run_id "
            "WHERE o.merged=0 AND o.durability='abandoned' AND " + _PR_RUNS + " LIMIT 1",
            _pr_run_args(subject_id, review_of),
        ).fetchone()
    )


def merge_verdict(c, subject_id: str, review_of: str) -> tuple[str, str]:
    """(state, durability) of the merge `review_of`, from the sweep's verdicts on its run rows.

    state: `final` (durability is a sweep verdict), `unjudgeable`, `pending`, `no_merge_row` or
    `conflict`."""
    rows = c.execute(
        "SELECT DISTINCT o.durability FROM runs r JOIN outcomes o ON o.run_id=r.run_id "
        "WHERE o.merged=1 AND " + _PR_RUNS,
        _pr_run_args(subject_id, review_of),
    ).fetchall()
    durabilities = {str(d or "pending") for (d,) in rows}
    if not durabilities:
        return "no_merge_row", ""
    final = durabilities & FINAL_MERGES
    if len(final) > 1:
        return "conflict", ",".join(sorted(final))
    if final:
        return "final", final.pop()
    if "unjudgeable" in durabilities:
        return "unjudgeable", "unjudgeable"
    return "pending", "pending"


def _owned(c, run_id: str):
    row = c.execute(
        "SELECT adjudicated_verdict, durability, failure_class, notes FROM outcomes WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if row is None:
        return None, False
    return row, str(row[3] or "").startswith(tuple(NOTE_PREFIXES.values()))


def _write(c, run_id: str, verdict, durability: str, failure_class, notes: str, counts: Counter):
    """Write (or re-write) this module's outcome row for `run_id`; never another writer's row."""
    existing, owned = _owned(c, run_id)
    if existing is not None and not owned:
        counts["foreign_outcome"] += 1
        return
    if existing is not None and tuple(existing[:3]) == (verdict, durability, failure_class):
        counts["graded" if verdict else "excluded"] += 1
        return
    if existing is not None:  # the evidence changed: replace, including NULLs
        c.execute(
            "UPDATE outcomes SET adjudicated_verdict=?, durability=?, failure_class=?, "
            "failure_class_origin=?, notes=?, durability_checked_ts=? WHERE run_id=?",
            (
                verdict,
                durability,
                failure_class,
                "own" if failure_class else None,
                notes,
                int(time.time()),
                run_id,
            ),
        )
    else:
        feedback._record_outcome_in_conn(
            c,
            run_id,
            adjudicated_verdict=verdict,
            durability=durability,
            notes=notes,
            failure_class=failure_class,
        )
    counts["written"] += 1
    counts["graded" if verdict else "excluded"] += 1


def _grace_seconds() -> int:
    # ONE constant with the sweep: a `done` holds for as long as a merge must hold to be durable.
    from durability_sweep import GRACE_DAYS

    return int(GRACE_DAYS) * 86400


def acted_followups(
    c, state: Path | None = None, *, round_lines: list[str] | None = None
) -> tuple[dict, Counter]:
    """{run_id: (follow-up issue, route)} for every closer `followup` decision the lane acted on.

    The closer writes the filed issue into the round item that filed it (`action` `followup`,
    `followup` the issue number, `route` when it is not `followup`). That item names the run when
    the lane recorded `judge.run_id`; before that, the run is the latest decision recorded for the
    same issue and PR at or before the round, and only when it is this `followup`, by the agent the
    item names. Anything else is `unattributed`, never guessed."""
    state = state or closer_state()
    counts: Counter = Counter()
    out: dict = {}
    for round_ts, _previous, item in _round_items(state, counts, lines=round_lines):
        judge = item["judge"]
        if item.get("action") != "followup" or judge.get("decision") != "followup":
            continue
        number, target, pr = item.get("followup"), str(item.get("target") or ""), item.get("pr")
        match = TARGET_RE.match(target)
        if not match or not str(number).isdigit() or not str(pr).isdigit():
            counts["followup_malformed"] += 1
            continue
        run_id = judge.get("run_id")
        if not run_id:
            # Every decision of the latest round that judged this issue and PR (a weak and a strong
            # judge can share one round); exactly one must be this agent's `followup`.
            rows = c.execute(
                "SELECT d.run_id, d.decision, r.agent FROM review_decisions d "
                "JOIN runs r ON r.run_id=d.run_id WHERE d.producer=? AND lower(d.subject_id)=? "
                "AND d.review_of=? AND d.judged_ts=(SELECT MAX(judged_ts) FROM review_decisions "
                "WHERE producer=? AND lower(subject_id)=? AND review_of=? AND judged_ts<=?)",
                (PRODUCER, target.lower(), f"{match['repo']}#{int(pr)}") * 2 + (round_ts,),
            ).fetchall()
            mine = [r for r in rows if r[2] == judge.get("provider")]
            if len(mine) != 1 or mine[0][1] != "followup":
                counts["followup_unattributed"] += 1
                continue
            run_id = mine[0][0]
        filed = (f"{match['repo']}#{int(number)}", str(item.get("route") or "followup"))
        if out.setdefault(run_id, filed) != filed:
            counts["followup_conflict"] += 1
            out[run_id] = None
    return {k: v for k, v in out.items() if v}, counts


def _round_decision(c, judge: dict, target: str, review_of: str, round_ts: int, kind: str):
    """The run of the `kind` decision a round item's `judge` names, or None.

    The item names the run when the lane recorded `judge.run_id` (it must be a recorded `kind`
    decision on the same issue and PR, so a run id from another item never grades this one);
    before that, it is the latest decision recorded for the same issue and PR at or before the round, by the agent the item names, and only when it is this `kind` (`acted_followups`'
    rule). Never guessed."""
    run_id = judge.get("run_id")
    if run_id:
        row = c.execute(
            "SELECT decision FROM review_decisions WHERE run_id=? AND producer=? "
            "AND lower(subject_id)=? AND review_of=?",
            (run_id, PRODUCER, target.lower(), review_of),
        ).fetchone()
        return run_id if row and row[0] == kind else None
    rows = c.execute(
        "SELECT d.run_id, d.decision, r.agent FROM review_decisions d "
        "JOIN runs r ON r.run_id=d.run_id WHERE d.producer=? AND lower(d.subject_id)=? "
        "AND d.review_of=? AND d.judged_ts=(SELECT MAX(judged_ts) FROM review_decisions "
        "WHERE producer=? AND lower(subject_id)=? AND review_of=? AND judged_ts<=?)",
        (PRODUCER, target.lower(), review_of) * 2 + (round_ts,),
    ).fetchall()
    mine = [r for r in rows if r[2] == judge.get("provider")]
    return mine[0][0] if len(mine) == 1 and mine[0][1] == kind else None


def closed_on_claim(
    c, state: Path | None = None, *, round_lines: list[str] | None = None
) -> tuple[dict, Counter]:
    """{run_id: merge (`repo#pr`)} for every closer `evidence` / `repair` decision the lane CLOSED
    the issue on, and the merge that close relied on.

    Both decisions claim the work can be finished without a new issue: `evidence` that it is done
    and the issue's own test commands will show it, `repair` that ONE focused PR on top of main
    finishes it. The lane closes the issue on the claim only when its commands then pass (round
    item `close-met`, `evidence` PASS): for `evidence` on the merge it judged, the item's `pr`; for
    `repair` on the repair PR (`reason` "repaired by #N", `repair_pr` N). Such a decision is graded
    by that merge with the `close` rule: a close on work that did not hold is a FAIL, as it is for
    `close`. The repair decision is the one whose `repair-dispatch` item preceded the round items
    that first named that repair PR. Anything else is not counted here (no rule), never guessed."""
    state = state or closer_state()
    counts: Counter = Counter()
    out: dict = {}
    dispatch: dict = {}  # (target, pr) -> (round_ts, item) of the latest repair-dispatch
    repair_of: dict = {}  # (target, pr, repair pr) -> the dispatch current when it was first named
    for round_ts, _previous, item in _round_items(
        state, counts, judged_only=False, lines=round_lines
    ):
        target, pr = str(item.get("target") or ""), item.get("pr")
        match = TARGET_RE.match(target)
        if not match or not str(pr).isdigit():
            continue
        key = (target.lower(), int(pr))
        action = item.get("action")
        if action == "repair-dispatch":
            dispatch[key] = (round_ts, item)
            continue
        rpr = item.get("repair_pr")
        if str(rpr).isdigit():  # first naming with no dispatch before it: None, never a later one
            repair_of.setdefault((*key, int(rpr)), dispatch.get(key))
        if action != "close-met" or item.get("evidence") != "PASS":
            continue
        review_of = f"{match['repo']}#{int(pr)}"
        judge = item.get("judge") if isinstance(item.get("judge"), dict) else {}
        if judge.get("decision") == "evidence":
            run_id = _round_decision(c, judge, target, review_of, round_ts, "evidence")
            merge = review_of
        elif str(item.get("reason") or "").startswith("repaired by #") and str(rpr).isdigit():
            found = repair_of.get((*key, int(rpr)))
            dispatched = found[1].get("judge") if found else None
            if (
                found is None
                or not isinstance(dispatched, dict)
                or dispatched.get("decision") != "repair"
            ):
                counts["claim_unattributed:repair"] += 1
                continue
            run_id = _round_decision(c, dispatched, target, review_of, found[0], "repair")
            merge = f"{match['repo']}#{int(rpr)}"
        else:
            continue
        if not run_id:
            counts[f"claim_unattributed:{judge.get('decision') or 'repair'}"] += 1
            continue
        if out.setdefault(run_id, merge) != merge:
            counts["claim_conflict"] += 1
            out[run_id] = None
    return {k: v for k, v in out.items() if v}, counts


def _park_seat_dir(target: str, seats: tuple[Path, ...], subdir: str) -> bool:
    """True when `runs.target` is a production seat's park-triage `subdir` (exact; the host runner's
    clone is a fresh directory under `scratch/host-run/`). A directory beside it, such as
    `scratch/triage-dry`, is no seat's (`_non_production_runs`)."""
    for seat in seats:
        base = "offload:" + str(seat / "scratch" / subdir.rstrip("/"))
        if target == base or (subdir.endswith("/") and target.startswith(base + "/")):
            return True
    return False


def park_triage_decisions(
    c, state: Path | None = None, *, round_lines: list[str] | None = None
) -> tuple[dict, Counter]:
    """{run_id: (action, `repo#n`, round_ts)} for every park-triage answer in the closer's rounds
    (`phase` park-triage, `action` `triage:<cause>`, `collect:<verdict>` or `host:<verdict>`).

    The item names its run when the lane recorded `run_id` (closer-core from 2026-12-17); it must be
    a review run on the item's own subject. Before that, the runs are the review runs on that subject
    from a production seat's park-triage directory inside the round (after the previous round's end,
    at or before this one's), and they are paired with the round's items of that kind on that issue
    from the last: the last item takes the latest run, the one before it the run before that. A
    re-judge that changed nothing (a probe or a long wait sent back) is a run with no item of its
    own, so the item keeps the latest; a `host` answer whose host run failed is judged again in the
    same round (2026-11/12: seven times), and the two items each keep their own run. An item with no
    run left is `park_unattributed` (a host run that failed before any agent ran, a CLI fallback),
    never guessed."""
    state = state or closer_state()
    counts: Counter = Counter()
    seats = seat_states(state)
    groups: dict = {}  # (round_ts, previous, kind, subject) -> [(action, target, run_id or None)]
    for round_ts, previous, item in _round_items(
        state, counts, judged_only=False, lines=round_lines
    ):
        if item.get("phase") != "park-triage":
            continue
        action = str(item.get("action") or "")
        kind, _sep, answer = action.partition(":")
        if kind not in PARK_KINDS or not answer or answer == "elsewhere":
            continue  # not an answer (probe reads, revives), or a host run another seat makes
        target = str(item.get("target") or "")
        if not TARGET_RE.match(target):
            counts["park_malformed"] += 1
            continue
        key = (round_ts, int(previous or 0), kind, (PARK_KINDS[kind][0] + target).lower())
        groups.setdefault(key, []).append((action, target, item.get("run_id")))
    out: dict = {}
    for (round_ts, previous, kind, subject), items in groups.items():
        named = {str(r) for _a, _t, r in items if r}
        rows = c.execute(
            "SELECT run_id, target FROM runs WHERE task_type='review' "
            "AND lower(json_extract(routing_metadata,'$.subject_id'))=? AND ts>? AND ts<=? "
            "ORDER BY ts DESC, run_id DESC",
            (subject, previous, round_ts),
        ).fetchall()
        free = [
            str(r[0])
            for r in rows
            if _park_seat_dir(str(r[1]), seats, PARK_KINDS[kind][1]) and str(r[0]) not in named
        ]
        for action, target, run_id in reversed(items):
            if run_id:
                row = c.execute(
                    "SELECT lower(json_extract(routing_metadata,'$.subject_id')) FROM runs "
                    "WHERE run_id=? AND task_type='review'",
                    (run_id,),
                ).fetchone()
                if not row or row[0] != subject:
                    counts["park_run_mismatch"] += 1
                    continue
            elif free:
                run_id = free.pop(0)
            else:
                counts["park_unattributed"] += 1
                continue
            entry = (action, target, round_ts)
            if out.setdefault(str(run_id), entry) != entry:
                counts["park_conflict"] += 1
                out[str(run_id)] = None
    return {k: v for k, v in out.items() if v}, counts


def _park_no_round_item(c, state: Path, now: int, park: dict, no_rule: dict, counts: Counter):
    """Collector and host-runner runs from a production seat that no round item names, past the
    decision window: the round that ran them recorded no answer (a crash, a hosted round that never
    arrived). Park-triage judge runs with no item are `_unrecorded_runs`' (`judge_kind`)."""
    seats = seat_states(state)
    for run_id, target, ts, subject in c.execute(
        "SELECT run_id, target, ts, json_extract(routing_metadata,'$.subject_id') FROM runs "
        "WHERE task_type='review' AND (json_extract(routing_metadata,'$.subject_id') LIKE ? "
        "OR json_extract(routing_metadata,'$.subject_id') LIKE ?)",
        (PARK_KINDS["collect"][0] + "%", PARK_KINDS["host"][0] + "%"),
    ):
        kind = "collect" if str(subject).startswith(PARK_KINDS["collect"][0]) else "host"
        if str(run_id) in park or not _park_seat_dir(str(target), seats, PARK_KINDS[kind][1]):
            continue
        if int(ts or 0) > now - DECISION_RECORD_WINDOW_SECONDS:
            counts["park_unrecorded_in_window"] += 1
            continue
        no_rule[str(run_id)] = _no_rule_entry(PRODUCER, f"park_no_round_item:{kind}", subject)


_ISSUE_FIELDS = (
    "state stateReason closedAt "
    "timelineItems(itemTypes:[REOPENED_EVENT,CLOSED_EVENT],last:50){nodes{__typename "
    "... on ReopenedEvent{createdAt} ... on ClosedEvent{createdAt}}} "
    "closedByPullRequestsReferences(first:25,includeClosedPrs:true){pageInfo{hasNextPage} "
    "nodes{number merged mergedAt repository{nameWithOwner}}}"
)


def _gh_graphql(query: str):
    import subprocess

    try:
        r = subprocess.run(
            ["gh", "api", "graphql", "-f", "query=" + query],
            capture_output=True,
            text=True,
            timeout=120,
        )
        return json.loads(r.stdout).get("data") if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired, AssertionError):
        # AssertionError is the tests/conftest.py real-gh guard (#2177): GitHub did not answer.
        return None


def issue_fates(issues, *, _gh=None) -> dict:
    """{`repo#n`: issue record, or None when GitHub did not answer} in batches of GH_BATCH."""
    gh = _gh or _gh_graphql
    keys = sorted(set(issues))
    out: dict = {}
    for i in range(0, len(keys), GH_BATCH):
        chunk = keys[i : i + GH_BATCH]
        parts = []
        for k, key in enumerate(chunk):
            repo, number = key.rsplit("#", 1)
            owner, name = repo.split("/", 1)
            parts.append(
                f'i{k}: repository(owner:"{owner}",name:"{name}"){{issue(number:{int(number)})'
                f"{{{_ISSUE_FIELDS}}}}}"
            )
        data = gh("query{" + " ".join(parts) + "}")
        for k, key in enumerate(chunk):
            node = (data or {}).get(f"i{k}") if isinstance(data, dict) else None
            out[key] = node.get("issue") if isinstance(node, dict) else None
    return out


def _gh_ts(value) -> int | None:
    return _round_ts(str(value or "").replace(".000Z", "Z"))


def grade_done(issue: dict | None, judged_ts: int, now: int, grace: int):
    """(verdict, durability, why) for an acted opener `done`, or (None, state, why) to wait."""
    if not issue:
        return None, "gh_unanswered", ""
    events = [
        (n.get("__typename"), _gh_ts(n.get("createdAt")))
        for n in issue["timelineItems"]["nodes"]
        if n
    ]
    # The judge's close is the last close at or before the round that recorded it (the round's
    # timestamp is written after the close); a reopen counts from that close on, never before it.
    closes = [ts for kind, ts in events if kind == "ClosedEvent" and ts is not None]
    anchor = max((ts for ts in closes if ts <= judged_ts), default=judged_ts)
    reopens = [
        ts for kind, ts in events if kind == "ReopenedEvent" and ts is not None and ts >= anchor
    ]
    if reopens or issue.get("state") == "OPEN":
        when = time.strftime("%Y-%m-%d", time.gmtime(min(reopens))) if reopens else "since"
        return (
            "FAIL",
            "reopened",
            f"the issue was reopened ({when}) after the judge closed it as done",
        )
    if now - judged_ts < grace:
        return None, "done_in_grace", ""
    return (
        "PASS",
        "durable",
        f"the issue stayed closed {grace // 86400} days after the judge closed it",
    )


def closing_merged_prs(
    filed: str, issue: dict, *, delivery_since: int | None = None
) -> list[str] | None:
    """Sorted closing PRs merged since the optional cutoff, or None if GitHub's evidence is incomplete."""
    closing = issue["closedByPullRequestsReferences"]
    if (closing.get("pageInfo") or {}).get("hasNextPage"):
        return None
    repo = filed.rsplit("#", 1)[0]
    prs = set()
    for node in closing["nodes"]:
        if not node or not node["merged"]:
            continue
        if delivery_since is not None:
            merged_at = _gh_ts(node.get("mergedAt"))
            if merged_at is None:
                return None
            if merged_at < delivery_since:
                continue
        # A PR in another repository can close the issue.
        pr_repo = (node.get("repository") or {}).get("nameWithOwner") or repo
        prs.add(f"{pr_repo}#{int(node['number'])}")
    return sorted(prs)


def grade_followup(c, filed: str, issue: dict | None, *, delivery_since: int | None = None):
    """(verdict, durability, failure_class, why) for a filed follow-up, or (None, state, ...) to wait."""
    if not issue:
        return None, "gh_unanswered", None, ""
    if issue.get("state") != "CLOSED":
        return None, "followup_open", None, ""
    closed = time.strftime("%Y-%m-%d", time.gmtime(_gh_ts(issue.get("closedAt")) or 0))
    reason = str(issue.get("stateReason") or "")
    if reason in NOT_DONE_REASONS:
        return "FAIL", "abandoned", None, f"{filed} was closed {reason.lower()} on {closed}"
    prs = closing_merged_prs(filed, issue, delivery_since=delivery_since)
    if prs is None:
        return None, "closing_prs_truncated", None, ""  # wait for complete closing PR evidence
    if not prs:
        return None, "closed_without_merge", None, ""
    verdicts = {pr: merge_verdict(c, filed, pr) for pr in prs}
    states = {state for state, _d in verdicts.values()}
    for waiting in ("conflict", "pending", "no_merge_row"):
        if waiting in states:
            return None, waiting, None, ""
    finals = {d for state, d in verdicts.values() if state == "final"}
    names = ", ".join(prs)
    if states == {"final"} and finals == {"durable"}:
        return "PASS", "durable", None, f"{filed} was closed by merged {names}, judged durable"
    if finals - {"durable"}:
        # The filed work merged and did not hold: that grades the implementer, not the claim that
        # the remainder was real work. No grade.
        return None, "followup_merge_failed", None, ""
    return None, "unjudgeable", feedback.UNJUDGEABLE_MERGE, f"the merge of {names} is unjudgeable"


def _no_rule_entry(producer: str, reason: str, subject) -> tuple[str, str]:
    """(reason, note) of a NO_OUTCOME_RULE row; the note carries this module's prefix."""
    return reason, (
        f"{NOTE_PREFIXES[producer]}{reason} on {subject or 'no subject'}; no outcome rule grades it"
    )


def _opener_round_runs(opener: Path, *, round_lines: list[str] | None = None) -> dict[str, tuple]:
    """{run_id: (decision, action)} for every opener round item that names its judge run."""
    out: dict[str, tuple] = {}
    for _ts, _previous, item in _round_items(opener, Counter(), lines=round_lines):
        run_id = item["judge"].get("run_id")
        if run_id:
            out[str(run_id)] = (item["judge"].get("decision"), item.get("action"))
    return out


def _park_triage_caller(state: Path) -> str:
    """`runs.target` of closer-core's park-triage judge (`closer_core`: `scratch/triage`). Its runs
    are review runs on the same learned bucket; a run a round item names is graded or given its
    reason by `_park_rows` (PARK TRIAGE), one no item names stays `judge_kind:park-triage`."""
    return "offload:" + str(state / "scratch" / "triage")


def seat_callers(state: Path, opener: Path) -> dict[str, str]:
    """{runs.target: producer} of every production seat's lane judges (this machine's and hosted)."""
    callers: dict[str, str] = {}
    for seat in seat_states(state):
        callers[_caller(seat)] = PRODUCER
        callers[_park_triage_caller(seat)] = PRODUCER
    for seat in seat_states(opener):
        callers[_caller(seat)] = OPENER
    return callers


def _unrecorded_runs(
    c,
    state: Path,
    opener: Path,
    now: int,
    no_rule: dict,
    counts: Counter,
    *,
    opener_round_runs: dict[str, tuple] | None = None,
):
    """Add every lane-judge run with no recorded decision, older than the window, to `no_rule`.

    Any production seat's run counts (`seat_callers`): a hosted judge's decision is recorded only
    when its closer ledger row reaches this machine, and its opener round never does."""
    callers = seat_callers(state, opener)
    named = opener_round_runs if opener_round_runs is not None else _opener_round_runs(opener)
    for run_id, target, ts, subject in c.execute(
        "SELECT r.run_id, r.target, r.ts, json_extract(r.routing_metadata,'$.subject_id') "
        "FROM runs r LEFT JOIN review_decisions d ON d.run_id=r.run_id "
        f"WHERE r.task_type='review' AND r.target IN ({','.join('?' * len(callers))}) "
        "AND d.run_id IS NULL",
        tuple(callers),
    ):
        if int(ts or 0) > now - DECISION_RECORD_WINDOW_SECONDS:
            counts["unrecorded_in_window"] += 1
            continue
        decision, action = named.get(str(run_id), (None, None))
        if action is not None and action == OPENER_ACTED.get(decision):
            # Acted on and not recorded: an opener `start` whose PR is not linked yet waits.
            counts["unrecorded_acted"] += 1
            continue
        kind = str(subject or "").split(":", 1)[0] if ":" in str(subject or "") else None
        if kind and not TARGET_RE.match(str(subject)):
            reason = f"judge_kind:{kind}"  # another judge's run on the lane's seat (park triage)
        elif action is not None:
            reason = f"not_acted:{action}"
        else:
            reason = "no_decision_recorded"  # failed, answered unusably, or superseded
        no_rule[str(run_id)] = _no_rule_entry(callers[target], reason, subject)


def _non_production_runs(c, callers: dict[str, str], counts: Counter) -> dict:
    """{run_id: (reason, notes)} for every lane-judge run recorded from a lane state no production
    seat runs on: a dry run or a test that redirected the lane's state but not its Brain.

    The shape is a lane judge's (a `review` offload from `<state>/scratch` or its park-triage
    directory, on a lane subject); the state is not a seat's (`seat_callers`). Immediate: such a run
    is no production judgement, and no seat will record or act on it."""
    out: dict = {}
    globs = " OR ".join("target GLOB ?" for _ in LANE_JUDGE_TARGET_GLOBS)
    for run_id, target, subject in c.execute(
        "SELECT run_id, target, json_extract(routing_metadata,'$.subject_id') FROM runs "
        f"WHERE task_type='review' AND ({globs})",
        LANE_JUDGE_TARGET_GLOBS,
    ):
        subject = str(subject or "")
        lane_subject = TARGET_RE.match(subject.split(":", 1)[-1])  # `park-triage:<repo>#<n>` too
        if target in callers or not lane_subject:
            continue
        state = str(target)[len("offload:") :].rsplit("/scratch", 1)[0]
        producer = OPENER if "opener" in Path(state).name else PRODUCER
        counts["non_production_run"] += 1
        if _caller(Path(state)) in callers:  # a seat's state, from a directory no lane writes
            where = (
                f"recorded from {str(target)[len('offload:') :]}, beside the seat's judge directory, "
                "which no lane writes (a manual or dry run)"
            )
        else:
            where = f"recorded from lane state {state}, which no production seat runs on (a dry run or a test)"
        out[str(run_id)] = (
            "non_production_caller",
            f"{NOTE_PREFIXES[producer]}non_production_caller on {subject}; {where}",
        )
    return out


# The classes this module writes for a run nothing will grade; it reconciles both by set equality.
UNGRADED_CLASSES = (feedback.NO_OUTCOME_RULE, feedback.NON_PRODUCTION_RUN)


def _reconcile_no_rule(c, no_rule: dict, counts: Counter, non_production: dict | None = None):
    """Make this module's NO_OUTCOME_RULE rows exactly `no_rule`, and its NON_PRODUCTION_RUN rows
    exactly `non_production`: write the missing, clear the rest.

    A row is never written over another writer's row, nor over this module's verdict or another
    class: a graded run is not ungraded by a later pass."""
    wanted = {run_id: (*entry, feedback.NO_OUTCOME_RULE) for run_id, entry in no_rule.items()}
    wanted.update(
        (run_id, (*entry, feedback.NON_PRODUCTION_RUN))
        for run_id, entry in (non_production or {}).items()
    )
    for run_id, (reason, notes, fclass) in sorted(wanted.items()):
        existing, owned = _owned(c, run_id)
        if existing is not None and not owned:
            counts["foreign_outcome"] += 1
            continue
        if existing is not None and (existing[0] or existing[2] not in (None, *UNGRADED_CLASSES)):
            counts["no_rule_kept_grade"] += 1
            continue
        if fclass == feedback.NO_OUTCOME_RULE:
            counts[f"no_rule:{reason.split(':', 1)[0]}"] += 1
            counts["no_outcome_rule"] += 1
        row = (None, feedback.DURABILITY_UNJUDGEABLE, fclass, notes)
        if existing is not None and tuple(existing) == row:
            continue
        if existing is not None:
            c.execute("DELETE FROM outcomes WHERE run_id=?", (run_id,))
        feedback._record_outcome_in_conn(
            c,
            run_id,
            durability=feedback.DURABILITY_UNJUDGEABLE,
            notes=notes,
            failure_class=fclass,
            propagate_lineage=False,
        )
        counts["no_rule_written" if fclass == feedback.NO_OUTCOME_RULE else "non_prod_written"] += 1
    prefixes = tuple(NOTE_PREFIXES.values())
    for run_id, notes, fclass in c.execute(
        f"SELECT run_id, notes, failure_class FROM outcomes WHERE failure_class IN "
        f"({','.join('?' * len(UNGRADED_CLASSES))})",
        UNGRADED_CLASSES,
    ).fetchall():
        if wanted.get(str(run_id), (None, None, None))[2] != fclass and str(notes or "").startswith(
            prefixes
        ):
            c.execute("DELETE FROM outcomes WHERE run_id=? AND failure_class=?", (run_id, fclass))
            counts[
                "no_rule_cleared" if fclass == feedback.NO_OUTCOME_RULE else "non_prod_cleared"
            ] += 1


def _park_rows(
    c,
    state: Path,
    now: int,
    no_rule: dict,
    counts: Counter,
    *,
    round_lines: list[str] | None = None,
) -> list:
    """Park triage's answers: the closing and delivery claims to grade from GitHub, as
    (run_id, action, `repo#n`, round_ts); every other answer goes to `no_rule` with its reason.

    Runs `_unrecorded_runs` took as `judge_kind:park-triage` lose that entry when a round item names
    them. A graded row is final. A `converge` no-rule reason only GitHub can give (`PARK_GH_NO_RULE`)
    is final once written, and is carried into `no_rule` unchanged, so the reconcile keeps it."""
    park, more = park_triage_decisions(c, state, round_lines=round_lines)
    counts.update({k: v for k, v in more.items() if k.startswith("park_")})
    rows: list = []
    for run_id, (action, target, round_ts) in sorted(park.items()):
        no_rule.pop(run_id, None)
        kind, answer = action.split(":", 1)
        if action in PARK_CLOSING or action in PARK_DELIVERY:
            existing, owned = _owned(c, run_id)
            if owned and (existing[0] or existing[2] not in (None, feedback.NO_OUTCOME_RULE)):
                counts["park_final"] += 1
                continue
            carried = (
                owned
                and existing[2] == feedback.NO_OUTCOME_RULE
                and next((r for r in PARK_GH_NO_RULE if f"{r} on " in str(existing[3])), None)
            )
            if carried:
                no_rule[run_id] = _no_rule_entry(PRODUCER, carried, target)
                continue
            rows.append((run_id, action, target, round_ts))
            continue
        if kind == "triage":
            reason = f"park_triage_cause:{answer}"  # a wait or an owner question: no fact grades it
        elif answer in PARK_UNUSABLE:
            reason = f"{kind}_unusable:{answer}"
        else:
            reason = (
                f"{kind}_answer:{answer}"  # not_met / cannot: closes nothing, no fact grades it
            )
        no_rule[run_id] = _no_rule_entry(PRODUCER, reason, target)
    _park_no_round_item(c, state, now, park, no_rule, counts)
    return rows


def _write_no_rule(c, run_id: str, entry: tuple[str, str], counts: Counter):
    """Write one NO_OUTCOME_RULE row now, as `_reconcile_no_rule` would (for a reason only the GitHub
    read gives; later passes carry it into the reconcile set)."""
    reason, notes = entry
    existing, owned = _owned(c, run_id)
    if existing is not None and not owned:
        counts["foreign_outcome"] += 1
        return
    row = (None, feedback.DURABILITY_UNJUDGEABLE, feedback.NO_OUTCOME_RULE, notes)
    if existing is not None and tuple(existing) == row:
        return
    if existing is not None:
        c.execute("DELETE FROM outcomes WHERE run_id=?", (run_id,))
    feedback._record_outcome_in_conn(
        c,
        run_id,
        durability=feedback.DURABILITY_UNJUDGEABLE,
        notes=notes,
        failure_class=feedback.NO_OUTCOME_RULE,
        propagate_lineage=False,
    )
    counts["no_rule_written"] += 1
    counts[f"no_rule:{reason.split(':', 1)[0]}"] += 1
    counts["no_outcome_rule"] += 1


def _grade_park(c, rows: list, fates: dict, now: int, grace: int, counts: Counter):
    """Grade park triage's closing claims by a reopen (`grade_done`) and its `converge` revives by
    the issue's delivery (`grade_followup`); GitHub unanswered waits."""
    for run_id, action, target, round_ts in rows:
        issue = fates.get(target)
        if action in PARK_CLOSING:
            verdict, durability, why = grade_done(issue, round_ts, now, grace)
            if verdict is None:
                counts[f"park_wait:{durability}"] += 1
                continue
            _write(
                c,
                run_id,
                verdict,
                durability,
                None,
                f"{NOTE_PREFIX}park triage {action} on {target}; the lane closed the issue on it; "
                + why.replace(" as done", ""),
                counts,
            )
            counts[f"park_{verdict.lower()}:{action}"] += 1
            continue
        verdict, durability, failure_class, why = grade_followup(
            c, target, issue, delivery_since=round_ts
        )
        if verdict is None and failure_class is None:
            reason = {
                "closed_without_merge": "converge_closed_without_merge",
                "followup_merge_failed": "converge_merge_failed",
            }.get(durability)
            if (
                durability == "no_merge_row"
                and issue
                and any(
                    not has_pr_run(c, target, pr)
                    for pr in closing_merged_prs(target, issue, delivery_since=round_ts) or []
                )
            ):
                reason = "converge_no_tracked_run"  # the sweep can never judge that merge
            if reason is None:
                counts[f"park_wait:{durability}"] += 1
                continue
            _write_no_rule(c, run_id, _no_rule_entry(PRODUCER, reason, target), counts)
            continue
        _write(
            c,
            run_id,
            verdict,
            durability,
            failure_class,
            f"{NOTE_PREFIX}park triage {action} on {target}; the lane revived the issue with a "
            f"changed input; {why}",
            counts,
        )
        counts[f"park_{(verdict or 'excluded').lower()}:{action}"] += 1


def label(
    state: Path | None = None,
    *,
    opener: Path | None = None,
    filed: dict | None = None,
    now: int | None = None,
    _gh=None,
) -> Counter:
    """Grade every recorded decision that has an outcome rule, and mark every lane-judge run no rule
    can grade (NO_OUTCOME_RULE); idempotent.

    `filed` is `acted_followups`' map; without it, it is read from the closer's round records."""
    counts: Counter = Counter()
    now = int(time.time()) if now is None else int(now)
    state = state or closer_state()
    opener = opener or opener_state()
    closer_lines, _closer_file_counts = _read_round_lines(state)
    opener_lines, _opener_file_counts = _read_round_lines(opener)
    opener_round_runs = _opener_round_runs(opener, round_lines=opener_lines)
    no_rule: dict[str, tuple[str, str]] = {}
    with feedback._conn() as c:
        if filed is None:
            filed, more = acted_followups(c, state, round_lines=closer_lines)
            counts.update({k: v for k, v in more.items() if k.startswith("followup_")})
        closed_on, more = closed_on_claim(c, state, round_lines=closer_lines)
        counts.update({k: v for k, v in more.items() if k.startswith("claim_")})
        decisions = c.execute(
            "SELECT run_id, producer, subject_id, review_of, decision, judged_ts FROM review_decisions "
            "ORDER BY run_id"
        ).fetchall()
        done_rows: list = []
        followup_rows: list = []
        unmerged_starts: list = []
        for run_id, producer, subject_id, review_of, decision, judged_ts in decisions:
            claim = producer == PRODUCER and decision in CLAIM_GRADED
            if claim and run_id not in closed_on:
                # The lane did not close the issue on it: what it claimed has no machine fact.
                counts[f"awaiting_rule:{decision}"] += 1
                no_rule[run_id] = _no_rule_entry(producer, f"not_closed_on:{decision}", subject_id)
                continue
            if not claim and decision not in GRADED.get(producer, ()):
                counts[f"awaiting_rule:{decision}"] += 1
                no_rule[run_id] = _no_rule_entry(producer, f"no_rule_for:{decision}", subject_id)
                continue
            if claim or decision in MERGE_GRADED.get(producer, ()):
                # A claim is graded by the merge the lane's close relied on (`closed_on_claim`).
                review_of = closed_on[run_id] if claim else review_of
                if not review_of:
                    counts[f"awaiting_rule:{decision}"] += 1
                    no_rule[run_id] = _no_rule_entry(
                        producer, f"no_reviewed_pr:{decision}", subject_id
                    )
                    continue
                merge_state, durability = merge_verdict(c, subject_id, review_of)
                if merge_state == "no_merge_row" and not has_pr_run(c, subject_id, review_of):
                    # No tracked run made the PR (a Renovate PR, say): the sweep, which this rule
                    # reads, judges a merge only on its run rows, so it can never judge this one.
                    if judged_ts is None or int(judged_ts) <= now - DECISION_RECORD_WINDOW_SECONDS:
                        counts["no_tracked_run"] += 1
                        no_rule[run_id] = _no_rule_entry(
                            producer, f"no_tracked_run:{decision}", subject_id
                        )
                    else:
                        counts["no_merge_row"] += 1  # its run may yet be recorded (journal, ingest)
                    continue
                if merge_state == "no_merge_row" and closed_unmerged(c, subject_id, review_of):
                    if producer == OPENER:
                        # The started PR never merged. The start claimed the issue was worth
                        # starting: graded by the issue's own fate, as a filed follow-up is.
                        unmerged_starts.append((run_id, subject_id, review_of))
                    else:
                        # A closer `close` on a PR that never merged: no rule (what `close` claims
                        # about a PR that did not merge is not one machine fact).
                        counts["pr_closed_unmerged"] += 1
                        no_rule[run_id] = _no_rule_entry(
                            producer, f"{decision}_on_unmerged_pr", subject_id
                        )
                    continue
                if merge_state in {"pending", "no_merge_row", "conflict"}:
                    counts[merge_state] += 1
                    continue
                if merge_state == "final":
                    verdict = "PASS" if durability == "durable" else "FAIL"
                    failure_class = None
                else:
                    verdict, failure_class = None, feedback.UNJUDGEABLE_MERGE
                notes = (
                    f"{NOTE_PREFIXES[producer]}{decision} on {subject_id}; "
                    f"{'the lane closed the issue on it; ' if claim else ''}the merge of "
                    f"{review_of} was judged {durability} by the durability sweep"
                )
                _write(c, run_id, verdict, durability, failure_class, notes, counts)
                continue
            existing, owned = _owned(c, run_id)
            # final: the issue is not re-read (a NO_OUTCOME_RULE row is not final: a filing wins)
            if owned and (existing[0] or existing[2] not in (None, feedback.NO_OUTCOME_RULE)):
                counts["graded"] += 1
                continue
            if producer == OPENER:  # `done`: acted rows only (ingest_rounds keeps closed-done)
                if judged_ts is None:
                    counts["done_no_time"] += 1
                    no_rule[run_id] = _no_rule_entry(producer, "done_no_time", subject_id)
                    continue
                done_rows.append((run_id, subject_id, int(judged_ts)))
            elif run_id not in filed:
                counts["followup_not_acted"] += 1  # judged, never filed (or filed unattributably)
                no_rule[run_id] = _no_rule_entry(producer, "followup_not_filed", subject_id)
            elif filed[run_id][1] != "followup":
                # A `[backlog]` issue is parked by design (no agent, nothing waits on it): its fate
                # says nothing about whether the remainder was real. No rule.
                counts["followup_backlog_route"] += 1
                no_rule[run_id] = _no_rule_entry(producer, "followup_backlog_route", subject_id)
            else:
                followup_rows.append((run_id, subject_id, filed[run_id][0]))
        _unrecorded_runs(
            c, state, opener, now, no_rule, counts, opener_round_runs=opener_round_runs
        )
        park_rows = _park_rows(c, state, now, no_rule, counts, round_lines=closer_lines)
        non_production = _non_production_runs(c, seat_callers(state, opener), counts)
        _reconcile_no_rule(c, no_rule, counts, non_production)
        if not done_rows and not followup_rows and not unmerged_starts and not park_rows:
            return counts
        c.commit()  # end the write transaction: the GitHub read must not hold the Brain's lock
        fates = issue_fates(
            [s for _r, s, _t in done_rows]
            + [f for _r, _s, f in followup_rows]
            + [s for _r, s, _p in unmerged_starts]
            + [t for _r, _a, t, _ts in park_rows],
            _gh=_gh,
        )
        for run_id, subject_id, review_of in unmerged_starts:
            verdict, durability, failure_class, why = grade_followup(
                c, subject_id, fates.get(subject_id)
            )
            if verdict is None and failure_class is None:
                counts[f"start_unmerged:{durability}"] += 1
                continue
            _write(
                c,
                run_id,
                verdict,
                durability,
                failure_class,
                f"{OPENER_NOTE_PREFIX}start on {subject_id}; the started {review_of} closed "
                f"unmerged; {why}",
                counts,
            )
        grace = _grace_seconds()
        for run_id, subject_id, judged_ts in done_rows:
            verdict, durability, why = grade_done(fates.get(subject_id), judged_ts, now, grace)
            if verdict is None:
                counts[durability] += 1
                continue
            _write(
                c,
                run_id,
                verdict,
                durability,
                None,
                f"{OPENER_NOTE_PREFIX}done on {subject_id}; {why}",
                counts,
            )
        _grade_park(c, park_rows, fates, now, grace, counts)
        for run_id, subject_id, issue in followup_rows:
            verdict, durability, failure_class, why = grade_followup(c, issue, fates.get(issue))
            if verdict is None and failure_class is None:
                counts[durability] += 1
                continue
            _write(
                c,
                run_id,
                verdict,
                durability,
                failure_class,
                f"{NOTE_PREFIX}followup on {subject_id}; {why}",
                counts,
            )
    return counts


def run(state: Path | None = None, opener: Path | None = None) -> dict:
    return {
        "ingest": dict(ingest(state)),
        "rounds": dict(ingest_rounds(PRODUCER, state)),
        "opener_rounds": dict(ingest_rounds(OPENER, opener)),
        "label": dict(label(state, opener=opener)),
    }


def restore(*, no_rule_only: bool = False) -> int:
    """Delete this module's outcome rows (only its NO_OUTCOME_RULE and NON_PRODUCTION_RUN rows with
    `no_rule_only`)."""
    only = " AND failure_class IN (?,?)" if no_rule_only else ""
    extra = UNGRADED_CLASSES if no_rule_only else ()
    with feedback._conn() as c:
        return sum(
            c.execute(
                "DELETE FROM outcomes WHERE notes LIKE ?" + only, (prefix + "%", *extra)
            ).rowcount
            for prefix in NOTE_PREFIXES.values()
        )


def no_rule_line(lab) -> str:
    """The NO_OUTCOME_RULE line, every pass: its total (zero is printed), why, and what it cleared."""
    why = ", ".join(
        f"{k.split(':', 1)[1]} {v}" for k, v in sorted(lab.items()) if k.startswith("no_rule:")
    )
    return (
        f"review_outcomes: no outcome rule {lab.get('no_outcome_rule', 0)}"
        f"{' (' + why + ')' if why else ''}; written {lab.get('no_rule_written', 0)}, cleared "
        f"{lab.get('no_rule_cleared', 0)} (a rule or a wait covers it now), kept a grade "
        f"{lab.get('no_rule_kept_grade', 0)}; judge runs with no decision yet: in the "
        f"{DECISION_RECORD_WINDOW_SECONDS // 3600} h window {lab.get('unrecorded_in_window', 0)}, "
        f"acted and waiting {lab.get('unrecorded_acted', 0)}; from no production seat (a dry run "
        f"or a test) {lab.get('non_production_run', 0)}, written {lab.get('non_prod_written', 0)}, "
        f"cleared {lab.get('non_prod_cleared', 0)}"
    )


def park_line(lab) -> str:
    """Park triage's grades, every pass (zero printed): graded this pass by answer, already final,
    waiting, and the joins that failed."""
    graded = {
        k.split(":", 1)[1] + " " + k.split(":", 1)[0][len("park_") :]: v
        for k, v in lab.items()
        if k.startswith(("park_pass:", "park_fail:", "park_excluded:"))
    }
    waits = ", ".join(
        f"{k.split(':', 1)[1]} {v}" for k, v in sorted(lab.items()) if k.startswith("park_wait:")
    )
    return (
        f"review_outcomes: park triage graded {sum(graded.values())} this pass"
        f"{' (' + ', '.join(f'{k} {v}' for k, v in sorted(graded.items())) + ')' if graded else ''}, "
        f"final before {lab.get('park_final', 0)}; waiting {sum(v for k, v in lab.items() if k.startswith('park_wait:'))}"
        f"{' (' + waits + ')' if waits else ''}; unattributed {lab.get('park_unattributed', 0)}, run "
        f"mismatch {lab.get('park_run_mismatch', 0)}, conflict {lab.get('park_conflict', 0)}; "
        f"collector or host run with no round item, in the window {lab.get('park_unrecorded_in_window', 0)}"
    )


def _db_ro():
    import sqlite3

    return sqlite3.connect(Path(feedback.DB_PATH).resolve().as_uri() + "?mode=ro", uri=True)


def _chain(c, producer: str, state: Path, since: int) -> tuple[dict, Counter]:
    chain: dict = defaultdict(Counter)
    prefix = NOTE_PREFIXES[producer]
    for agent, ts, decision, verdict, notes, fclass in c.execute(
        "SELECT r.agent, r.ts, d.decision, o.adjudicated_verdict, o.notes, o.failure_class "
        "FROM runs r LEFT JOIN review_decisions d ON d.run_id=r.run_id AND d.producer=? "
        "LEFT JOIN outcomes o ON o.run_id=r.run_id "
        "WHERE r.task_type='review' AND r.target=?",
        (producer, _caller(state)),
    ):
        row = chain[agent]
        row["judge_runs"] += 1
        post = ts >= since
        row["post_deploy_runs"] += post
        row["no_rule"] += fclass == feedback.NO_OUTCOME_RULE
        if decision is None:
            continue
        row["decision_recorded"] += 1
        row["post_deploy_decisions"] += post
        row[f"decision:{decision}"] += 1
        if str(notes or "").startswith(prefix) and fclass != feedback.NO_OUTCOME_RULE:
            if verdict:
                row["outcome"] += 1
                row["pass" if verdict == "PASS" else "fail"] += 1
                row[f"outcome:{decision}"] += 1
                row[f"{'pass' if verdict == 'PASS' else 'fail'}:{decision}"] += 1
                row["post_deploy_outcome"] += post
            else:
                row["excluded"] += 1
    totals: Counter = Counter()
    for row in chain.values():
        totals.update(row)
    return {a: dict(r) for a, r in sorted(chain.items())}, totals


def probe(since: int | None = None) -> dict:
    """The value chain per family, from the situation population (every lane-judge run).

    `since` (default `PASS_SINCE`, the first unit's deploy) bounds the pass number to closer-judge
    runs made after deploy; the chain counts are all-time."""
    with feedback._conn():  # ensure the table exists before a read-only open
        pass
    c = _db_ro()
    try:
        since = int(since if since is not None else PASS_SINCE)
        families, totals = _chain(c, PRODUCER, closer_state(), since)
        opener_families, opener_totals = _chain(c, OPENER, opener_state(), since)
        post = totals["post_deploy_outcome"]
        acted = acted_pass(c, int(time.time()))
        return {
            "acted_pass": acted,
            "judge_seats": judge_seats(fresh=True),
            "since": since,
            "families": families,
            "totals": dict(totals),
            "opener": {"families": opener_families, "totals": dict(opener_totals)},
            "pass_number": {
                "measure": "graded closer-judge review outcomes on runs made after deploy",
                "value": post,
                "pass_at": PASS_OUTCOMES,
                "passed": post >= PASS_OUTCOMES,
            },
        }
    finally:
        c.close()


def _summary(name: str, graded: str, t: dict) -> str:
    return (
        f"review outcomes ({name}): judge runs {t.get('judge_runs', 0)}; decision recorded "
        f"{t.get('decision_recorded', 0)}; {graded} {t.get('decision:' + graded, 0)}; graded "
        f"{t.get('outcome', 0)} (PASS {t.get('pass', 0)}, FAIL {t.get('fail', 0)}); "
        f"excluded {t.get('excluded', 0)}; no outcome rule {t.get('no_rule', 0)}"
    )


def _family_lines(families: dict, graded: str) -> list[str]:
    return [
        f"  {agent}: runs {row.get('judge_runs', 0)}, decisions {row.get('decision_recorded', 0)}, "
        f"{graded} {row.get('decision:' + graded, 0)}, graded {row.get('outcome', 0)} "
        f"(PASS {row.get('pass', 0)}, FAIL {row.get('fail', 0)})"
        for agent, row in families.items()
    ]


def format_probe(result: dict) -> str:
    t = result["totals"]
    lines = [_summary("closer judge", "close", t), *_family_lines(result["families"], "close")]
    opener = result.get("opener") or {"families": {}, "totals": {}}
    lines += [
        _summary("opener judge", "start", opener["totals"]),
        *_family_lines(opener["families"], "start"),
    ]
    for name, producer_totals in (("closer", t), ("opener", opener["totals"])):
        graded = GRADED[PRODUCER] | CLAIM_GRADED if name == "closer" else GRADED[OPENER]
        for decision in sorted(graded):
            lines.append(
                f"rule {name} {decision}: decisions {producer_totals.get('decision:' + decision, 0)}, "
                f"graded {producer_totals.get('outcome:' + decision, 0)} "
                f"(PASS {producer_totals.get('pass:' + decision, 0)}, "
                f"FAIL {producer_totals.get('fail:' + decision, 0)})"
            )
    pn = result["pass_number"]
    lines.append(
        f"post-deploy ingest coverage: decisions {t.get('post_deploy_decisions', 0)} of "
        f"{t.get('post_deploy_runs', 0)} judge runs (a run with no decision answered unusably, "
        "was one of two same-agent runs on its issue in one round, or is not in a round record yet)"
    )
    lines.append(
        f"post-deploy outcomes {pn['value']} / {pn['pass_at']} ({'PASS' if pn['passed'] else 'not yet'}; "
        f"runs since {time.strftime('%Y-%m-%dT%H:%MZ', time.gmtime(result['since']))})"
    )
    acted = result.get("acted_pass")
    if acted:
        when = (
            "awaiting the first weekly relearn after grading began"
            if acted["since"] is None
            else "since " + time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(acted["since"]))
        )
        lines.append(
            f"judge picks from graded weights {acted['value']} / {acted['pass_at']} "
            f"({'PASS' if acted['passed'] else 'not yet'}; {when})"
        )
    if result.get("judge_seats"):
        lines.append(seats_line(result["judge_seats"]))
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--json", action="store_true")
    p = sub.add_parser("probe")
    p.add_argument("--since", type=int)
    p.add_argument("--json", action="store_true")
    rs = sub.add_parser("restore")
    rs.add_argument("--no-rule-only", action="store_true", help="only the NO_OUTCOME_RULE rows")
    args = ap.parse_args(argv)
    if args.cmd == "run":
        out = run()
        # The hourly tick ran the grader (capability ledger evidence; never raises).
        feedback._capability_daily_heartbeat("review-outcomes", "invocation", ref="tick")
        if args.json:
            print(json.dumps(out, sort_keys=True))
        else:
            # Monitoring for the judge seats (cursor on probation, muse's review rung), every tick.
            print(seats_line(judge_seats(fresh=True)))
            lab = out["label"]
            i = Counter(out["ingest"]) + Counter(out["rounds"]) + Counter(out["opener_rounds"])
            awaiting_rule = sum(v for k, v in lab.items() if k.startswith("awaiting_rule:"))
            skipped = ", ".join(
                f"{k} {i[k]}"
                for k in (
                    "resolved_by_log",
                    "ambiguous",
                    "no_run",
                    "not_acted",
                    "no_pr_yet",
                    "rounds_missing",
                )
                if i.get(k)
            )
            unmerged_start = ", ".join(
                f"{k.split(':', 1)[1]} {v}"
                for k, v in sorted(lab.items())
                if k.startswith("start_unmerged:")
            )
            print(
                f"review_outcomes: ingested {i.get('recorded', 0)} new decisions ({i.get('known', 0)} known"
                f"{'; ' + skipped if skipped else ''}); "
                f"graded {lab.get('graded', 0)} (written {lab.get('written', 0)}), excluded {lab.get('excluded', 0)}; "
                f"awaiting the sweep {lab.get('pending', 0)}, drainable {lab.get('pending', 0)}; "
                f"no merged run row {lab.get('no_merge_row', 0)} (re-read every pass); "
                f"close on a PR closed unmerged {lab.get('pr_closed_unmerged', 0)} (final, no rule); "
                f"start on a PR closed unmerged, by the issue: {unmerged_start or 'none waiting'}; "
                f"conflict {lab.get('conflict', 0)}; decision kind with no rule {awaiting_rule}; "
                f"followup: open {lab.get('followup_open', 0)} (drains when the issue closes), "
                f"backlog route {lab.get('followup_backlog_route', 0)}, not acted "
                f"{lab.get('followup_not_acted', 0)}, closed without a merge "
                f"{lab.get('closed_without_merge', 0)}, merge failed {lab.get('followup_merge_failed', 0)}; "
                f"done: in grace {lab.get('done_in_grace', 0)} (drains at the sweep's grace); "
                f"GitHub unanswered {lab.get('gh_unanswered', 0)} (re-read every pass)"
            )
            print(no_rule_line(lab))
            print(park_line(lab))
        return 0
    if args.cmd == "probe":
        res = probe(args.since)
        print(json.dumps(res, sort_keys=True) if args.json else format_probe(res))
        return 0
    print(f"review_outcomes: deleted {restore(no_rule_only=args.no_rule_only)} outcome rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
