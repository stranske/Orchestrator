# Product contract

Eleven core functions the Orchestrator promises to its operator and fleet lanes, each with a
command that checks it and an observable result. This list is the product boundary: it is not the
capability ledger (that names every switch and gate) and it does not add new schedules or reports.

Issue [#1998](https://github.com/stranske/Orchestrator/issues/1998); audit source 2026-12-23 at
`5bb1820a`.

## 1. Agent capacity and budget-aware routing

See each agent's capacity and keep work away from one that is over budget.

**Module:** `capacity.py`

**Check:** `python3 src/capacity.py`

**Expected result:** JSON snapshot with per-agent `status` in `ok`, `warn`, or `shed`. Changing an
agent's usage input and re-running, then comparing `python3 src/router.py --recommend-receiver
implement`, routes away from an agent in `shed`.

## 2. Route work to an agent

Route a piece of work to an agent for a task type and hold set.

**Module:** `router.py`

**Check:** `python3 src/router.py --recommend-receiver implement`

**Expected result:** JSON naming a chosen `agent` and a `reason`; varying `task_type` or the
`--allowed` agent list changes the pick when capacity or learned order differs.

## 3. Hand work to an agent and record the result

Hand work to an agent and get a recorded Brain row for the run.

**Module:** `dispatcher.py`

**Check:** `python3 src/dispatcher.py offload --help`

**Expected result:** Help documents the synchronous offload CLI; a completed
`python3 src/dispatcher.py offload …` run leaves a matching `run_id` row in the Brain queryable with
`python3 src/feedback.py completion-events --limit 1 --json`.

## 4. Outcomes change later routing

Stored outcomes update learned route weights used on the next plan.

**Module:** `relearn_report.py`

**Check:** `python3 src/relearn_report.py --dry-run --json`

**Expected result:** JSON report with per-`task_type` `learned_order` and observation counts;
flipping stored PASS/FAIL outcomes in the Brain and re-running changes `learned_order` for that task
type.

## 5. Merge only when safe

Terminal merge is blocked until review floor, exact head, and runtime acceptance criteria pass.

**Module:** `merge_guard.py`

**Check:** `python3 src/merge_guard.py stranske/Orchestrator#1 --expected-head <sha>` (dry-run by
default)

**Expected result:** JSON with `dry_run: true`, `blocked` and `reason` on an unready PR; a clean,
ready PR at the named head reports `blocked: false` and names merge preflight, not an executed merge.

## 6. Local loop drives a PR and reports state

The local keepalive loop acts on labelled PRs and reports whether GitHub agrees.

**Module:** `local_loop.py`

**Check:** `python3 src/local_loop.py status --json`

**Expected result:** JSON listing tracked PRs with `github_state` (open/merged/closed) and loop
`status` fields that can be compared to live GitHub for the same head.

## 7. Ask which capability applies

Advise which capability fits a described task, with tighter binding when the caller names a surface.

**Module:** `capability_advisor.py`

**Check:** `python3 src/capability_advisor.py "fix flaky test" --json` and
`python3 src/capability_advisor.py "fix flaky test" --surface keepalive --json`

**Expected result:** Both emit ranked capability lists; the surface-qualified call puts
surface-bound entries first and marks unbound capabilities after the bound set.

## 8. Owner sees what works and what needs a decision

Weekly switch review and the observability dashboard summarize capability outcomes and attention
items.

**Module:** `switch_review.py`

**Check:** `python3 src/switch_review.py --json`; `python3 src/observability_dashboard.py --json
--no-capacity`

**Expected result:** Switch review JSON includes per-capability demand, invocations, and renewal
hints; dashboard JSON reports outcome coverage, durability failures, and actionability buckets.

## 9. Experiments compare agents on the same work

A/B experiments run the same subject across agents and record a comparable winner.

**Module:** `exp_abcd.py`

**Check:** `python3 src/exp_abcd.py status <exp_id>`

**Expected result:** Per-agent status with diff stats and evaluation progress; two experiments on
the same spec with different winning agents show different leaders in stored evaluation matrices.

## 10. Durability is judged after merge

Post-merge durability is classified for learning, without mutating production on a dry run.

**Module:** `durability_sweep.py`

**Check:** `python3 src/durability_sweep.py --dry-run`

**Expected result:** Summary counts of `durable`, `broke_later`, and excluded classes for merged
work; no Brain writes when `--dry-run` is set.

## 11. Hosted seat takes over when local seats stop

When local controller passes stop, the hosted seat runs the same lanes from shared state; the router
on that seat has no local agent slots.

**Module:** `router.py`

**Check:** `ORCH_LOCAL_AGENT_CAP=0 python3 src/router.py --selftest`

**Expected result:** Selftest passes with hosted-seat policy: `local_agent_cap` is `(0,
ORCH_LOCAL_AGENT_CAP=0)` and `local_capacity` reports no drainable local agents so work offloads to
hosted keepalive (see `ARCHITECTURE.md` hosted-seat section and `.github/workflows/lane-seat.yml`
staleness gate on the lanes `state` branch).