# Issue #1102 — capability_advisor Gate coverage evidence

Recorded before any edit to `src/capability_advisor.py` on 2026-11-05. This report
uses the recovered Gate `coverage.json` artifacts. It does not mix them with PR #650's
local cohort.

## Real-input acceptance

- Check date: 2026-11-05
- Python: Python 3.14.9 (/opt/hostedtoolcache/Python/3.14.9/x64/bin/python3)
- /opt/anaconda3/bin/python3 is absent on this runner
- Attempts: 1
- Elapsed: 0.64 seconds
- Stop rule: Stop after 2 attempts or 120 seconds elapsed, whichever comes first. Do not start an attempt after 90 seconds have already elapsed.
- Ledger: temporary ORCH_LOCAL_RUNTIME with no capabilities.json; load_declared therefore saw no rows
- Command: set `ORCH_STATE_DIR`, `ORCH_LOCAL_RUNTIME`, and `ORCH_CAPABILITIES_PATH`
  to a fresh temporary directory, set `PYTHONPATH=src`, and run
  `python3 -c` with `capability_advisor.advise('add unit tests for the retry helper',
  repository='', record=False)`, printing `useful`, `confidence`, `task_types`,
  `capability_ids`, `dispatch_ready_count`, and `reason`.
- Outcome: `{"capability_ids": [], "confidence": "high", "dispatch_ready_count": 0, "reason": "classified as testgen, but no capability declares a trigger for that work", "task_types": ["testgen"], "useful": false}`

## Revisions and ranking

- Ranking source: https://github.com/stranske/Orchestrator/issues/647 (2026-10-16T21:09:09Z)
- Order: escaped defects, then churn, then uncovered mass
- Selected: `src/capability_advisor.py` rank 1, 68 reported uncovered units, 22 escaped-defect signals, churn 45 (fix commit touched this file)
- Left alone: src/adversarial.py, src/capabilities.py, src/capability_admission.py, src/runtime_ac.py
- A git recount over 2026-04-19..2026-10-16 on this path is 24 fix/revert touches and churn 46. It is not the selection record.
- PR #650 tests at head: `tests/test_capability_advisor_coverage.py` (13 tests).
- Base `ec9c7e09aaca054dac1d38151e766827b0658c43`: parent of PR #650's first commit aa0172d.
- Merge base `143ce07ceacae5f4d973219f1267045133825aa7`: main merged into the PR before the final commit; advisor slice matches base.
- Head `d477734a1d2ee3bb93daa599e6bb52b64c308678`: PR #650 head d477734, CI run whose gate-coverage artifact was recovered.
- Squash merge onto main: `d6e0d40057c60b19481c39f7f85015ad5c6c8731`.

## Measurement configuration

- Gate command: `python3 src/verify.py --coverage`
- CI shard command: `python3 src/verify.py --pytest-shard <n>/6 --coverage --shard-output shard-results`
- CI aggregate command: `python3 src/verify.py --aggregate shard-evidence --coverage`
- Artifact name: `gate-coverage` file `coverage.json`
- coverage.py 7.16.2, branch_coverage=False, source=['src'], parallel=True, relative_files=True, config `pyproject.toml` `[tool.coverage.run]` branch=False

## Comparable Gate results for src/capability_advisor.py

| Revision | CI run | Statements | Covered | Uncovered statements | Uncovered branches |
| --- | ---: | ---: | ---: | ---: | --- |
| `ec9c7e09aaca` | 38970976941 | 1593 | 1525 | 68 | unmeasured |
| `143ce07ceaca` | 38972960240 | 1593 | 1525 | 68 | unmeasured |
| `d477734a1d2e` | 38977286469 | 1602 | 1563 | 39 | unmeasured |

- Base artifact: https://github.com/stranske/Orchestrator/actions/runs/38970976941
- Merge-base artifact: https://github.com/stranske/Orchestrator/actions/runs/38972960240
- Head artifact: https://github.com/stranske/Orchestrator/actions/runs/38977286469
- Missing statements: 68 at base and at merge base, 39 at head.
- Statement reduction, base to head: 29.
- Statement reduction, merge base to head: 29.
- Uncovered branch locations: none. `meta.branch_coverage` is false, so branches were
  not measured. That is not a measured zero and it is not part of the reduction.
- Uncovered statement locations at base: [201, 202, 261, 521, 533, 534, 700, 701, 935, 938, 1684, 2125, 2133, 2186, 2187, 2206, 2207, 2211, 2225, 2226, 2228, 2493, 2537, 2538, 2551, 2552, 2682, 2693, 2697, 2698, 2703, 2790, 2801, 2802, 3013, 3014, 3030, 3031, 3815, 3913, 3940, 3941, 3948, 3949, 3950, 3951, 3952, 3954, 3955, 3957, 3958, 3959, 3960, 4208, 4545, 4606, 5115, 5252, 5261, 5545, 5549, 5550, 5551, 5552, 5553, 5554, 5568, 5569]
- Uncovered statement locations at head: [201, 202, 533, 534, 700, 701, 935, 938, 1684, 2206, 2207, 2211, 2228, 2703, 2790, 3013, 3014, 3815, 3913, 3940, 3941, 3948, 3949, 3950, 3951, 3952, 3954, 3955, 3957, 3958, 3959, 3960, 4208, 4545, 4606, 5115, 5252, 5261, 5578]

## Target

Issue #647 asked for about 60 fewer uncovered units. The comparable Gate statement reduction is 29. The shortfall on that measure is 31 statements. No branch reduction is claimed.

PR #650's local cohort went from 94 missing (1499/1593) to 61 missing (1532/1593), a drop of 33. The Gate base is 1525/1593 with 68 missing, so the local denominator is a different measurement. It is not added to the Gate reduction and it is not the 68-unit baseline.

Coverage delivered by #650, on the Gate statement measure: 29. Coverage added by this
successor is not in these artifacts and is not included in that 29.

The statements still missing at head, and why #650's tests did not execute them:

- `src/capability_advisor.py:201` — _dispatcher_task_type_capability import except. The except returns only when the import itself fails. PR #650 patches the helper after the import has succeeded, so this statement does not run.
- `src/capability_advisor.py:202` — return {} on that import failure. The except returns only when the import itself fails. PR #650 patches the helper after the import has succeeded, so this statement does not run.
- `src/capability_advisor.py:533` — _record_fact_missing import except. The except returns only when the import itself fails. PR #650 patches the helper after the import has succeeded, so this statement does not run.
- `src/capability_advisor.py:534` — return 0 on that import failure. The except returns only when the import itself fails. PR #650 patches the helper after the import has succeeded, so this statement does not run.
- `src/capability_advisor.py:700` — classification-miss path. advise swallows a capability_propensity.rank failure. PR #650's consult tests replace advise, so this except does not run.
- `src/capability_advisor.py:701` — pass on that rank failure. advise swallows a capability_propensity.rank failure. PR #650's consult tests replace advise, so this except does not run.
- `src/capability_advisor.py:935` — classified path. advise swallows a capability_propensity.rank failure. PR #650's consult tests replace advise, so this except does not run.
- `src/capability_advisor.py:938` — pass on that rank failure. The lines between the except and this pass are comments. advise swallows a capability_propensity.rank failure. PR #650's consult tests replace advise, so this except does not run.
- `src/capability_advisor.py:1684` — _promoted_index writes a binding_promotion event. PR #650 never passes a ledger event whose metadata source is binding_promotion.
- `src/capability_advisor.py:2206` — consult_phases_guarded finally-handler except (ValueError, OSError). PR #650 makes signal.signal raise before the alarm is armed, so this except is skipped.
- `src/capability_advisor.py:2207` — pass on that cleanup failure. Same unentered except as line 2206.
- `src/capability_advisor.py:2211` — _consult_expired raises TimeoutError. PR #650 never calls the SIGALRM handler.
- `src/capability_advisor.py:2228` — format_phase_consult success-row branch. PR #650 renders phase rows that carry an error, which takes the other branch.
- `src/capability_advisor.py:2703` — detect_observable_surface returns once the marker count reaches _SURFACE_MAX_MARKERS (6). PR #650's scan finds three markers.
- `src/capability_advisor.py:2790` — evaluate_precondition when the required repo fact has no registered probe. PR #650 registers an exploding probe, which is the failure branch.
- `src/capability_advisor.py:3013` — _record_auto_declines import except. The except returns only when the import itself fails. PR #650 patches the helper after the import has succeeded, so this statement does not run.
- `src/capability_advisor.py:3014` — return 0 on that import failure. The except returns only when the import itself fails. PR #650 patches the helper after the import has succeeded, so this statement does not run.
- `src/capability_advisor.py:3815` — restore SURFACE_BINDINGS['t-howto']. This is the else that writes a pre-existing SURFACE_BINDINGS entry back. PR #650 does not pre-seed that key, so the selftest takes the pop branch.
- `src/capability_advisor.py:3913` — restore SURFACE_BINDINGS['t-concept']. This is the else that writes a pre-existing SURFACE_BINDINGS entry back. PR #650 does not pre-seed that key, so the selftest takes the pop branch.
- `src/capability_advisor.py:3940` — Line 3940 of the front-door cases. This statement is inside _selftest_front_door, after the ledger-row gate. CI's bootstrapped ledger has no offload, codemod-campaign, or testgen-lane row, so ledger_rows_absent returns first. PR #650 does not seed those rows.
- `src/capability_advisor.py:3941` — Line 3941 of the front-door cases. This statement is inside _selftest_front_door, after the ledger-row gate. CI's bootstrapped ledger has no offload, codemod-campaign, or testgen-lane row, so ledger_rows_absent returns first. PR #650 does not seed those rows.
- `src/capability_advisor.py:3948` — Line 3948 of the front-door cases. This statement is inside _selftest_front_door, after the ledger-row gate. CI's bootstrapped ledger has no offload, codemod-campaign, or testgen-lane row, so ledger_rows_absent returns first. PR #650 does not seed those rows.
- `src/capability_advisor.py:3949` — Line 3949 of the front-door cases. This statement is inside _selftest_front_door, after the ledger-row gate. CI's bootstrapped ledger has no offload, codemod-campaign, or testgen-lane row, so ledger_rows_absent returns first. PR #650 does not seed those rows.
- `src/capability_advisor.py:3950` — Line 3950 of the front-door cases. This statement is inside _selftest_front_door, after the ledger-row gate. CI's bootstrapped ledger has no offload, codemod-campaign, or testgen-lane row, so ledger_rows_absent returns first. PR #650 does not seed those rows.
- `src/capability_advisor.py:3951` — Line 3951 of the front-door cases. This statement is inside _selftest_front_door, after the ledger-row gate. CI's bootstrapped ledger has no offload, codemod-campaign, or testgen-lane row, so ledger_rows_absent returns first. PR #650 does not seed those rows.
- `src/capability_advisor.py:3952` — Line 3952 of the front-door cases. This statement is inside _selftest_front_door, after the ledger-row gate. CI's bootstrapped ledger has no offload, codemod-campaign, or testgen-lane row, so ledger_rows_absent returns first. PR #650 does not seed those rows.
- `src/capability_advisor.py:3954` — Line 3954 of the front-door cases. This statement is inside _selftest_front_door, after the ledger-row gate. CI's bootstrapped ledger has no offload, codemod-campaign, or testgen-lane row, so ledger_rows_absent returns first. PR #650 does not seed those rows.
- `src/capability_advisor.py:3955` — Line 3955 of the front-door cases. This statement is inside _selftest_front_door, after the ledger-row gate. CI's bootstrapped ledger has no offload, codemod-campaign, or testgen-lane row, so ledger_rows_absent returns first. PR #650 does not seed those rows.
- `src/capability_advisor.py:3957` — Line 3957 of the front-door cases. This statement is inside _selftest_front_door, after the ledger-row gate. CI's bootstrapped ledger has no offload, codemod-campaign, or testgen-lane row, so ledger_rows_absent returns first. PR #650 does not seed those rows.
- `src/capability_advisor.py:3958` — Line 3958 of the front-door cases. This statement is inside _selftest_front_door, after the ledger-row gate. CI's bootstrapped ledger has no offload, codemod-campaign, or testgen-lane row, so ledger_rows_absent returns first. PR #650 does not seed those rows.
- `src/capability_advisor.py:3959` — Line 3959 of the front-door cases. This statement is inside _selftest_front_door, after the ledger-row gate. CI's bootstrapped ledger has no offload, codemod-campaign, or testgen-lane row, so ledger_rows_absent returns first. PR #650 does not seed those rows.
- `src/capability_advisor.py:3960` — Line 3960 of the front-door cases. This statement is inside _selftest_front_door, after the ledger-row gate. CI's bootstrapped ledger has no offload, codemod-campaign, or testgen-lane row, so ledger_rows_absent returns first. PR #650 does not seed those rows.
- `src/capability_advisor.py:4208` — restore SURFACE_BINDINGS['t-contra']. This is the else that writes a pre-existing SURFACE_BINDINGS entry back. PR #650 does not pre-seed that key, so the selftest takes the pop branch.
- `src/capability_advisor.py:4545` — restore SURFACE_BINDINGS['t-empty']. This is the else that writes a pre-existing SURFACE_BINDINGS entry back. PR #650 does not pre-seed that key, so the selftest takes the pop branch.
- `src/capability_advisor.py:4606` — restore SURFACE_BINDINGS['t-surface']. This is the else that writes a pre-existing SURFACE_BINDINGS entry back. PR #650 does not pre-seed that key, so the selftest takes the pop branch.
- `src/capability_advisor.py:5115` — restore SURFACE_BINDINGS['t-precond']. This is the else that writes a pre-existing SURFACE_BINDINGS entry back. PR #650 does not pre-seed that key, so the selftest takes the pop branch.
- `src/capability_advisor.py:5252` — FIX: assert over KNOWN_UNCONSULTED. This statement is the body of the KNOWN_UNCONSULTED loop. At d477734 that table is intentionally empty, so the loop body does not run. A temporary entry also fails the selftest's stale-table assert unless the surface is bound and unconsulted.
- `src/capability_advisor.py:5261` — --surface contradiction assert. This statement is the body of the KNOWN_UNCONSULTED loop. At d477734 that table is intentionally empty, so the loop body does not run. A temporary entry also fails the selftest's stale-table assert unless the surface is bound and unconsulted.
- `src/capability_advisor.py:5578` — main calls argparse's error when argv has no task. PR #650's CLI test always passes a task or --consult-tick-phases.

## Deliberate breaks (retired mutation log)

Each break was applied only in `tests/issue1102_coverage_evidence.py`, then the file was restored to its original bytes. The command for every row was:

`python3 -m pytest -q tests/test_issue1102_advisor_coverage_evidence.py -m "not slow" --tb=line -k <test>`

| Test | Break | Failing result | Restored result |
| --- | --- | --- | --- |
| `test_unmeasured_branches_are_not_counted_as_zero` | treat unmeasured branches as zero | exit 1, `assert 0 is None` | exit 0 |
| `test_measured_branches_stay_separate_from_statements` | drop branch locations from the unit total | exit 1, `assert 2 == 4` | exit 0 |
| `test_pr650_gate_slices_show_a_29_statement_reduction` | add one to the Gate statement reduction | exit 1, `assert 30 == 29` | exit 0 |
| `test_local_94_to_61_is_not_a_gate_reduction` | mark the local 94/61 cohort comparable | exit 1, `assert True is False` | exit 0 |
| `test_issue_647_ranking_selected_only_capability_advisor` | select `src/other.py` | exit 1, `assert ['src/other.py'] == ['src/capability_advisor.py']` | exit 0 |
| `test_every_remaining_head_statement_has_its_own_limit` | replace a head-statement limit with `"short"` | exit 1, `assert False` | exit 0 |
| `test_real_input_acceptance_matches_the_recorded_outcome_within_two_minutes` | record `useful=true` for the empty-ledger call | exit 1, outcome dict mismatch | exit 0 |
| `test_committed_report_matches_the_renderer_and_names_the_artifacts` | call unmeasured branches a measured zero in the report | exit 1, rendered report no longer matches this file | exit 0 |

## Successor path tests

These tests are in `tests/test_capability_advisor_coverage.py`. They execute the Gate-head
statements a caller can reach. They are not a new `coverage.json`, so they are not added to
the Gate reduction of 29. Issue #647 ranked `src/capability_advisor.py` first; the paths below
are the head statements that ranking left uncovered.

Reached by this successor, named by the behavior in the head report. The `current` numbers are
prose that no test pins; they were re-derived from the code on 2026-12-06 (Wave 1 bindings moved them) and drift
whenever the module grows, so find a statement by the behaviour and test named here:

- Dispatcher import failure: head 201-202, current 201-202. `test_dispatcher_import_failure_degrades_direct_entry`
- Fact-missing import failure: head 533-534, current 540-541. `test_propensity_import_failure_records_nothing`
- Auto-decline import failure: head 3013-3014, current 3167-3168. Same test.
- Classification-miss rank failure: head 700-701, current 707-708. `test_classification_miss_survives_unreadable_propensity`
- Classified rank failure: head 935 and 938, current 941 and 945. `test_classified_advice_survives_unreadable_propensity`
- `binding_promotion` index write: head 1684, current 1805. `test_promoted_index_keeps_binding_promotion_events`
- Guarded-consult cleanup failure: head 2206-2207, current 2357-2358. `test_guarded_consult_swallows_alarm_cleanup_failure`
- SIGALRM handler: head 2211, current 2362. `test_consult_expiry_handler_raises_timeout`
- Successful phase row: head 2228, current 2379. `test_format_phase_consult_renders_a_successful_phase`
- Marker cap: head 2703, current 2857. `test_observable_surface_stops_once_six_markers_are_found`
- Unregistered repo-fact probe: head 2790, current 2944. `test_unregistered_repo_fact_probe_stays_unevaluated`
- CLI with no task: head 5578, current 5732. `test_cli_without_a_task_exits_with_the_three_ways_in`

Remaining head statements that this successor does not execute. Each limit names its statement by a
fragment that matches exactly one line; `test_selftest_only_paths_stay_recorded_as_limits` checks both
(pinned by fragment since 2026-12-11, because line numbers broke on every edit above them).

- `src/capability_advisor.py`, `SURFACE_BINDINGS["t-howto"] = real_surface` — else restores a pre-seeded t-howto entry; the selftest pops the key when it was absent, and production never pre-seeds that key
- `src/capability_advisor.py`, `SURFACE_BINDINGS["t-concept"] = real_surface` — else restores a pre-seeded t-concept entry; same pop-versus-restore split as t-howto
- `src/capability_advisor.py`, `SURFACE_BINDINGS["t-contra"] = real_binding` — else restores a pre-seeded t-contra entry inside _selftest_contraindications
- `src/capability_advisor.py`, `SURFACE_BINDINGS["t-empty"] = real_empty` — else restores a pre-seeded t-empty entry inside _selftest_bindings
- `src/capability_advisor.py`, `SURFACE_BINDINGS["t-surface"] = real` — else restores a pre-seeded t-surface entry inside _selftest_bindings
- `src/capability_advisor.py`, `SURFACE_BINDINGS["t-precond"] = real` — else restores a pre-seeded t-precond entry inside _selftest_preconditions
- `src/capability_advisor.py`, `for text, expected in cases:` — _selftest_front_door returns at the ledger-row gate unless offload, codemod-campaign, and testgen-lane are already registered; those rows are machine-local, and a stand-in ledger would not satisfy the real matcher assertions
- `src/capability_advisor.py`, `for surface, why in KNOWN_UNCONSULTED.items():` — the loop body is the tail of _selftest_findability, after that function has checked every consult-site caller; a copied assert would not execute these lines, and running the selftest section is the module selftest rather than a focused path test

## Deliberate breaks for the successor path tests

Each break was applied only in `tests/test_capability_advisor_coverage.py`, then the file was restored to its original bytes. The command for every row was:

`python3 -m pytest -q tests/test_capability_advisor_coverage.py -m "not slow" --tb=line -k <test>`

Checked 2026-11-05. Every broken run exited 1. Every restored rerun exited 0.

| Test | Break | Failing result | Restored result |
| --- | --- | --- | --- |
| `test_dispatcher_import_failure_degrades_direct_entry` | expect no import attempts | exit 1, `assert [] == ['dispatcher', 'dispatcher']` | exit 0 |
| `test_propensity_import_failure_records_nothing` | expect no import attempts | exit 1, `assert [] == ['capability_propensity', 'capability_propensity']` | exit 0 |
| `test_classification_miss_survives_unreadable_propensity` | expect confidence `high` | exit 1, `assert 'binding_only' == 'high'` | exit 0 |
| `test_classified_advice_survives_unreadable_propensity` | expect `useful` true | exit 1, `assert False is True` | exit 0 |
| `test_promoted_index_keeps_binding_promotion_events` | expect reason `unused` | exit 1, index diff `'used by hand'` | exit 0 |
| `test_guarded_consult_swallows_alarm_cleanup_failure` | expect no alarm calls | exit 1, `assert [] == [35, 0]` | exit 0 |
| `test_consult_expiry_handler_raises_timeout` | expect message `not the timeout` | exit 1, regex did not match `capability phase consult exceeded 30s` | exit 0 |
| `test_format_phase_consult_renders_a_successful_phase` | require `FAILED` in a success row | exit 1, `assert 'FAILED' in` the success line | exit 0 |
| `test_observable_surface_stops_once_six_markers_are_found` | expect 1 marker | exit 1, `assert 6 == 1` | exit 0 |
| `test_unregistered_repo_fact_probe_stays_unevaluated` | expect `requirement_met` false | exit 1, `assert None is False` | exit 0 |
| `test_cli_without_a_task_exits_with_the_three_ways_in` | expect exit code 0 | exit 1, `assert 2 == 0` | exit 0 |
| `test_selftest_only_paths_stay_recorded_as_limits` | point the t-howto limit at line 9999 | exit 1, `IndexError: list index out of range` | exit 0 |

## Temporary runtime roots

Checked 2026-11-05. The capability-advisor suite sets `ORCH_STATE_DIR` and `ORCH_LOCAL_RUNTIME` to a temporary directory's `state` and `runtime` children before importing `capability_advisor`. Paths already captured at import, including `capabilities.REG` and function defaults such as `capabilities.save`'s ledger path, are repointed for each test and restored when the test ends.

Files changed:

- `tests/advisor_hermetic.py`
- `tests/conftest.py`
- `tests/test_advisor_failure_boundaries.py`
- `tests/test_advisor_hermetic.py`
- `tests/test_advisor_live_rows.py`
- `tests/test_advisor_ranking_failure.py`
- `tests/test_capability_advisor_auto_decline.py`
- `tests/test_capability_advisor_cli_context.py`
- `tests/test_capability_advisor_coverage.py`
- `tests/test_capability_advisor_reach.py`
- `tests/test_capability_advisor_selftest_regressions.py`

## Deliberate breaks for the temporary-runtime tests

Each break was applied only in `tests/test_advisor_hermetic.py`, then the file was restored to its original bytes. The command for every row was:

`python3 -m pytest -q tests/test_advisor_hermetic.py -m "not slow" --tb=line -k <test>`

Checked 2026-11-05. Every broken run exited 1. Every restored rerun exited 0.

| Test | Break | Failing result | Restored result |
| --- | --- | --- | --- |
| `test_environment_is_assigned_before_the_advisor_import` | require the import to precede the environment assignment | exit 1, `assert 164 > 236` | exit 0 |
| `test_advisor_tests_use_temporary_runtime_roots_and_captured_defaults` | require state and runtime to be the same directory | exit 1, `assert .../state == .../runtime` | exit 0 |
| `test_fresh_import_binds_temporary_roots_then_restores_the_process` | require the fresh ledger path to sit outside the temporary runtime | exit 1, `assert not True` | exit 0 |
| `test_changed_files_record_matches_the_suite` | look for a heading the record does not contain | exit 1, `assert '## Missing heading' in` the report | exit 0 |

## External-operation guard

### PR #1152 continuation acceptance (recorded before code edits)

- Check date: 2026-11-08 (America/Chicago).
- Outcome: the exact pushed head passes CI pytest and flat exec-mirror shards,
  and the advisor-suite command below prints
  `external-operation attempts: 0 unexpected`.
- Interpreter: `/opt/anaconda3/bin/python3` (Python 3.12.2); no repository-selected
  virtual environment was found. Use this interpreter in place of `python3`
  in the advisor-suite command below, and first run
  `/opt/anaconda3/bin/python3 -m pytest -q tests/test_advisor_external_guard.py --tb=line`.
- Stop rule: two focused repair attempts or 20 minutes for local repair;
  two CI runs or 75 minutes total, whichever limit comes first.
- Initial head: `686d67b4141e241cde0ac6d0eea05010625c03d0`.
- CI run 42543896325 reports the same first failure in pytest and exec-mirror
  shard 1: `test_shard_lists_partition_every_collected_test_exactly_once` finds
  `tests/test_advisor_external_guard.py` unassigned in `config/test-shards.json`.
- Worktree inventory: this clean worktree is the only holder of the PR branch;
  no preserved holder for #1152 exists. The unrelated preserved #1129 ref was
  left intact.
- Complete integration diff reviewed, including coverage and selftest regressions:
  process/network blockers now come from the autouse private guard; prebound
  aliases remain covered by its audit hook. The separate live-runtime read hook
  and per-test attempt check remain in the coverage module. Selftest binding
  restoration and missing-ledger gates remain unchanged. No guard code or pins
  were changed, and no rebase was needed; existing implementation mutation
  evidence below is retained.
- Review follow-up (outside this demonstrated shard failure): removal of the
  combined external-operation self-check also removed its deliberate live-ledger
  read assertion. The live-read protection remains, but that self-check coverage
  should be restored separately.
- Reproduction: focused shard-partition test printed `1 failed in 26.99s`, naming
  only the new guard test module as unassigned. After assigning it once to shard
  1 and listing it as untimed, the same test printed `1 passed in 34.70s`.
- Initial guard check: `8 passed in 5.94s`,
  `external-operation attempts: 0 unexpected`.
- Initial advisor suite: `1 failed, 94 passed, 5 subtests passed in 49.29s`,
  `external-operation attempts: 0 unexpected`. The failed temporary-root assertion
  found the agent's default TMPDIR beneath `~/.codex/orchestrator`. Reruns use
  `TMPDIR=/private/tmp` so the temporary ledger is outside the live runtime;
  no test assertion or guard is weakened.
- Exact tested implementation head:
  `2bf229eacd267e8ae63cee372314f60856d0d769` (clean worktree).
  Both commands above were rerun with `TMPDIR=/private/tmp` on this commit:
  guard self-checks printed `8 passed in 1.82s`; the documented advisor suite
  printed `95 passed, 5 subtests passed in 21.86s`. Each printed
  `external-operation attempts: 0 unexpected`. This evidence-only update
  changes no test or implementation bytes. CI results for the pushed head are
  read from PR #1152, not inferred from these local results.
- Pushed head `a62ed2cf020801e142770d943c0675f6fabc676b` also passed the guard
  command (`8 passed in 1.57s`) and advisor suite (`95 passed, 5 subtests passed
  in 22.19s`), both with zero unexpected attempts. CI run 42554638315 passed all
  six pytest shards, all six flat exec-mirror shards, and both aggregates:
  checkout `15108 passed, 0 failed`; flat mirror `15087 passed, 0 failed`.
- Gate run 42554638697 subsequently exposed F401/F811 in the existing guard
  self-check module: its unused module import shared the fixture parameter name.
  Second focused repair removes only `import advisor_external_guard`; the
  existing explicit symbol imports still load that module. No fixture,
  assertion, patch target, audit event, or guard implementation changes.
  Required commands after this removal printed `8 passed in 0.31s` and
  `95 passed, 5 subtests passed in 6.46s`, both with
  `external-operation attempts: 0 unexpected`.
- Final pushed-head verification and CI readback are recorded separately in
  `~/.codex/orchestrator/measurement/pr-1152/` to avoid changing the tested commit
  just to insert its own hash. Earlier green CI is not evidence for a later head.

Checked 2026-11-05. PR #1082's guard is the audit hook in the merged closer repair: it records an attempt, then raises, and the per-test fixture fails if the record is still there after the test. Python cannot remove an audit hook, so that proposal cannot show the process callables restored. `tests/advisor_external_guard.py` keeps the record-before-raise behavior and the alias coverage of the hook. The hook returns immediately while no guard is on the stack. `subprocess.Popen`, `subprocess.run`, the other subprocess helpers, `os.system`, and the socket and `urlopen` entry points are patched on a private `MonkeyPatch`. Closing the guard restores those callables and then fails if an unexpected attempt remains, including an attempt whose `ExternalOperation` the caller caught. Attempts inside `expected()` are self-checks. `urllib.Request` is not adopted: CPython emits it when a `Request` object is constructed, before any connection. `test_advisor_hermetic.py` is outside the suite because it starts a real interpreter.

The suite fixture is `advisor_external_guard` in `tests/conftest.py`. The local process and socket patches in the advisor tests were removed so they cannot shadow it.

Command:

`python3 -m pytest -q tests/test_advisor_external_guard.py tests/test_capability_advisor_coverage.py tests/test_capability_advisor_cli_context.py tests/test_capability_advisor_selftest_regressions.py tests/test_capability_advisor_auto_decline.py tests/test_capability_advisor_reach.py tests/test_advisor_failure_boundaries.py tests/test_advisor_hermetic.py tests/test_advisor_live_rows.py tests/test_advisor_ranking_failure.py -m "not slow" --tb=line`

Result: 95 passed, 5 subtests passed, in 5.33s. The run printed `external-operation attempts: 0 unexpected`.

## Deliberate breaks for the guard self-checks

Each break was applied only in `tests/test_advisor_external_guard.py`, then the file was restored to its original bytes. The command for every row was:

`python3 -m pytest -q tests/test_advisor_external_guard.py -m "not slow" --tb=line -k <test>`

Checked 2026-11-05. Every broken run exited 1. Every restored rerun exited 0.

| Test | Break | Failing result | Restored result |
| --- | --- | --- | --- |
| `test_guard_scope_is_the_capability_advisor_suite` | treat `test_advisor_hermetic.py` as in the guard suite | exit 1, `assert False` | exit 0 |
| `test_suite_guard_patches_the_import_time_entry_points` | require the saved `Popen` not to be the import-time callable | exit 1, `assert <class 'subprocess.Popen'> is not _REAL_POPEN` | exit 0 |
| `test_process_and_network_operations_are_blocked_and_recorded` | require the patch record to say `audit` | exit 1, `assert 'patch' == 'audit'` | exit 0 |
| `test_expected_self_checks_are_not_unexpected_attempts` | require the self-check attempt to be unexpected | exit 1, `assert True is False` | exit 0 |
| `test_swallowed_attempt_fails_through_the_record_while_expected_attempts_do_not` | expect the swallowed failure to name `subprocess.Popen` | exit 1, pytest regex mismatch, message still names `subprocess.run` | exit 0 |
| `test_prebound_popen_records_via_the_audit_hook_before_starting` | require the pre-bound alias to record `via: patch` | exit 1, attempt dict diff (`audit` vs `patch`) | exit 0 |
| `test_test_monkeypatch_undo_does_not_remove_the_guard` | require `undo()` to leave a different `Popen` | exit 1, `assert blocked is not blocked` | exit 0 |
| `test_close_restores_patched_callables_and_disarms_the_audit_hook` | require `Popen` to stay patched after close | exit 1, `assert <class 'subprocess.Popen'> is not _REAL_POPEN` | exit 0 |

## Implementation mutations

These are deliberate implementation changes (not test changes) to verify the guard's
self-checks catch the corresponding failures. Each mutation was applied only in
`tests/advisor_external_guard.py`, then the file was restored to its original bytes.
Run each mutation in a fresh process.

| Implementation mutation | Test | Failing result | Restored result |
| --- | --- | --- | --- |
| Remove `self.record(label, "patch")` from `ExternalOperationGuard._blocker` | `test_swallowed_attempt_fails_through_the_record_while_expected_attempts_do_not` | exit 1, `AssertionError: + unexpected external-operation attempts: subprocess.run` and `assert [] == [True, False]` | exit 0 |
| Skip `patch.undo()` in `ExternalOperationGuard.close` (replace with `pass`) | `test_close_restores_patched_callables_and_disarms_the_audit_hook` | exit 1, `AssertionError: guard left patched state in place: subprocess.Popen, subprocess.run, ...` | exit 0 |

Commands:

```bash
# Mutation 1: Remove record-before-raise from _blocker
sed -i 's/            self.record(label, "patch")//' tests/advisor_external_guard.py
python3 -m pytest -q tests/test_advisor_external_guard.py::test_swallowed_attempt_fails_through_the_record_while_expected_attempts_do_not --tb=line
# Fails with: AssertionError: + unexpected external-operation attempts: subprocess.run
# Restore: git checkout tests/advisor_external_guard.py

# Mutation 2: Skip patch.undo() in close
sed -i 's/            patch.undo()/            pass  # patch.undo()/' tests/advisor_external_guard.py
python3 -m pytest -q tests/test_advisor_external_guard.py::test_close_restores_patched_callables_and_disarms_the_audit_hook --tb=line
# Fails with: AssertionError: guard left patched state in place: subprocess.Popen, ...
# Restore: git checkout tests/advisor_external_guard.py
```

### Issue #1270 rebase and verification

- Rebase onto main (`origin/main` at `2d2309fa`) preserving hermetic advisor fixtures and autouse advisor external guard.
- Shards reconciled in `config/test-shards.json` with `tests/test_advisor_external_guard.py` assigned to untimed modules and shard 1.
- Focused verification run (T4):
  `pytest -q tests/test_advisor_external_guard.py tests/test_capability_advisor_coverage.py`
  Result: 36 passed in 1.62s, `external-operation attempts: 0 unexpected`.
- Acceptance criteria suite (A4):
  `pytest -q tests/test_advisor_external_guard.py tests/test_capability_advisor_coverage.py tests/test_capability_advisor_cli_context.py tests/test_capability_advisor_selftest_regressions.py`
  Result: 43 passed in 1.90s, `external-operation attempts: 0 unexpected`.
- Both deliberate-break mutations rerun and verified:
  Mutation 1 (omit attempt recording): fails `test_swallowed_attempt_fails_through_the_record_while_expected_attempts_do_not`, reverted clean.
  Mutation 2 (skip undo on teardown): fails `test_close_restores_patched_callables_and_disarms_the_audit_hook`, reverted clean.

### Keepalive Round 2 verification audit

- CI run 42827683401 on commit e60e1317 confirmed green: all 6 pytest + coverage shards, all 6 exec-mirror shards, and aggregate verification passed.
- Transient GitHub Actions concurrency cancellation on parallel autofix job (run 42829531959) cleared.
- Independent verification of all acceptance criteria A1-A5 and tasks T1-T4 confirmed green.

