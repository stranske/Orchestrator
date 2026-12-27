<!-- bootstrap for cursor on issue #2139 run:52054277218-1 -->

## First broken step (#2139)

**Step:** `usable` (between `invocation` and `acted_on`).

**Reader:** `review_outcomes.value_chain()` in `src/review_outcomes.py`, consumed by
`value_chain_monitor._review_outcomes_counts()` for the `review-outcomes` row.

**What went wrong:** `usable` counted lane-judge runs with a graded PASS/FAIL outcome
(`graded = ours and bool(verdict)`), while `acted_on` counted judge picks drawn from graded
`review` route weights (`_drawn_from_grades`: bucket `review`, `learned_n_obs > 0`, after the
first relearn). Those are different units — a weight-drawn pick can await sweep with no verdict
yet — so `acted_on` could exceed `usable`.

**Live counts (observer 2026-12-27 03:44Z):** `acted_on 4284 > usable 1300` →
`inconsistent: review-outcomes`.

**Query (capability own record):** Brain SQL in `review_outcomes.value_chain`:

```sql
SELECT r.ts, d.producer, d.decision, o.notes, o.adjudicated_verdict, r.routing_metadata, o.failure_class
FROM runs r
LEFT JOIN review_decisions d ON d.run_id = r.run_id
LEFT JOIN outcomes o ON o.run_id = r.run_id
WHERE r.task_type = 'review' AND r.target IN (<closer judge>, <opener judge>) AND r.ts BETWEEN ? AND ?
```

**Fix:** count `usable` with the same `_drawn_from_grades` predicate as `acted_on` (one unit along
the chain).

## `switch_review` / value-chain row (after fix, fixture Brain)

This runner has no populated production Brain; row below is from the regression fixture
(same readers as `switch_review` uses via `value_chain_monitor.report`).

**After fix:**

```text
review-outcomes: demand 2; invocation 2; usable 2 (lane-judge picks drawn from graded review weights (bucket review, n_obs>0)); acted_on 2; outcome 1 (+1 sweep); success 1 (judge runs picked from graded review weights, then graded PASS); first_break works
```

No `inconsistent: review-outcomes` line; `integrity: consistent`.

**Before fix (same fixture, old `usable` = graded PASS/FAIL only):**

`chain_violations`: `acted_on 2 > usable 1` (equivalent to live `4284 > 1300` violation class).

## Regression test — deliberate break

`tests/test_review_outcomes_value_chain.py` builds the `review-outcomes` row through
`value_chain_monitor.report` (same path as `switch_review.py`).

```bash
# Restore defect: in review_outcomes.value_chain use n["usable"] += graded instead of += drawn
PYTHONPATH=src python3 -m pytest \
  tests/test_review_outcomes_value_chain.py::test_grading_pass_fail_as_usable_made_the_chain_inconsistent \
  -m "not slow" -q
# FAILED test_grading_pass_fail_as_usable_made_the_chain_inconsistent
# assert (row["usable"], row["acted_on"], old_usable) == (2, 2, 1)
# assert (1, 2, 1) == (2, 2, 1)  # usable 1 (graded only) vs acted_on 2 (weight-drawn)

# With fix reverted (and full module)
PYTHONPATH=src python3 -m pytest tests/test_review_outcomes_value_chain.py -m "not slow" -q
# 6 passed (includes test_monitor_row_inconsistent_with_pre_2139_usable_reader: integrity + inconsistent line)
```

## Post-deploy (acceptance)

Pending merge: next weekly `value-chain-monitor` run on the owner mirror should read
`review-outcomes` as consistent and `instrument_findings` should close #2139 automatically.