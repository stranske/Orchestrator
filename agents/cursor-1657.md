<!-- bootstrap for cursor on issue #1657 run:48287672452-1 -->

# Issue 1657 — PR #1649 acceptance evidence (in progress)

Checked 2026-12-09T18:30 UTC (live GitHub API: PR #1649 head still `6c271321…`, base still pre–#1654 `e8c78138`, named Evidence check still `failure`; `write_evidence_run_record` derivation now requires `branch_regenerated_after_baseline_merge`).

## PR body task reconciliation (2026-12-09)

Apply on PR #1658 when editing the body (this runner’s `GITHUB_TOKEN`/`GH_TOKEN` are not usable for `gh`/`curl` — use a tokened environment or merge-guard host):

- Copy checkbox blocks from `tests/fixtures/issue-1657-pr-body-task-checkboxes.md` into PR #1658 (Tasks, Additional PR tasks, Acceptance Criteria).
- Leave unchecked until Maint 52 regenerates #1649 and the next `sync-core` round completes: writing the post-regeneration classification record, Evidence check **passed** on the recorded head, and sync-core classification without the pin-conflict finding.
- **Progress after reconciliation:** 6/14 checkboxes complete (8 unchecked; 6 tasks blocked on Maint 52 regeneration + sync-core classification).
- Machine-readable reconciliation: `tests/fixtures/issue-1657-pr-task-reconciliation.json`.

## Evidence run record (task 1 — recorded)

Located with `gh pr checks 1649 --repo stranske/Orchestrator --json name,state,link`, then
`gh run view 48250985738 --repo stranske/Orchestrator --json conclusion,headSha,status,url`
(public GitHub API on this runner when `gh` lacks `GH_TOKEN`):

| Field | Value |
| --- | --- |
| Sync PR head SHA | `6c271321df0e56b8fe8350c29b491df9b397d1c2` |
| Named Evidence check | `verify.py aggregate + combined coverage` |
| Workflow run | [48250985738](https://github.com/stranske/Orchestrator/actions/runs/48250985738) |
| Check run | [148123234378](https://github.com/stranske/Orchestrator/actions/runs/48250985738/job/148123234378) |
| Check conclusion on that head | `failure` |

**Blocker:** the branch still bases on pre–#1654 main (`e8c78138`); Maint 52 has not regenerated #1649 after merge `7caec9a9` landed the #1653 baseline. Acceptance A1 stays open until a new head gets a **passing** run on that check.

Machine-readable mirror: `tests/fixtures/issue-1657-pr-1649-ci-evidence.json` (guarded by
`test_issue_1657_pr_1649_evidence_run_record_has_task_fields`,
`test_issue_1657_pr_1649_ci_evidence_record_matches_measurement`,
`test_issue_1657_pr_1649_ci_evidence_record_matches_workflow_discovery`,
`test_issue_1657_pr_1649_ci_evidence_record_matches_github_check_runs`,
`test_issue_1657_pr_1649_ci_evidence_record_matches_gh_run_view`, and
`test_issue_1657_pr_1649_ci_evidence_discovery_matches_github_check_runs`).

## Local test record (task 2 — recorded)

Named gate: `test_baseline_accepts_measured_sync_pr_1649_toolchain` (`tests/test_ci_gate_config.py`).

Repository test command (exit 0), deliberate-break subprocess replay (exit 1 on stale Black marker, exit 0 restored), and combined-output revisions: `tests/fixtures/issue-1657-pr-1649-local-gate-replay.json` (guarded by `test_issue_1657_pr_1649_local_gate_replay_record` and `test_issue_1657_pr_1649_deliberate_break_record`).

## #1649 sync-core classification (task 3 — pending scaffold)

Incomplete pending the next completed sync-core round after Maint 52 regenerates #1649. Machine-readable
placeholder: `tests/fixtures/issue-1657-pr-1649-sync-core-classification.json` (guarded by
`test_issue_1657_pr_1649_sync_core_classification_record` and
`test_issue_1657_pr_1649_acceptance_records_cross_consistency`). Fill `classified_head_sha`,
`sync_core_round_id`, and `disposition` when the native round clears the pin-conflict finding.
