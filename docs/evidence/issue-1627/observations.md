# Issue 1627 evidence

Checked 2026-12-09 UTC. The [Maint 52 sync job](https://github.com/stranske/Workflows/actions/runs/48139603249/job/147737633216) regenerated Orchestrator #1578 from `fd308189debdd53a446599fc4072a1fbf1a574d3` to `8ff7b5b087676ba5903f390d707feab14d1780a6` at 2026-12-08T19:14:45Z.

`gh run view 48139775972 -R stranske/Orchestrator --json headSha,conclusion,jobs` reports that exact head and overall conclusion `success`. The job `verify.py aggregate in the flat exec-mirror shape` concluded `success` at 2026-12-08T19:18:17Z. The PR check rollup reports `SUCCESS` for the same job and head. This satisfies T1 and A1. [CI job](https://github.com/stranske/Orchestrator/actions/runs/48139775972/job/147739354106).

The first completed sync-core round after #1625 merged at 2026-12-08T17:03:13Z was `20261208T171544Z`, recorded at 2026-12-08T17:15:50Z in `~/.codex/orchestrator/sync-core/rounds.jsonl`. It classified `stranske/Orchestrator#1578` as `repair-refresh-pending` and recorded `verify.py aggregate in the flat exec-mirror shape: fails on a pin-only PR and passes on main (pin-conflict)`. T2 and A2 remain unmet because the first post-merge round retained the finding before the branch regenerated.

The first completed round after the regeneration, `20261208T192850Z` (recorded at 2026-12-08T19:28:55Z), classified #1578 as `review-finding`, owned by Workflows. Its sole reason was `1 unresolved review thread(s) on synced files`. The latest round in the `tail -n 10` readback, `20261209T034500Z` (recorded at 2026-12-09T03:49:42Z), showed the same classification and reason. Both rounds show the flat exec-mirror finding cleared after regeneration while the separate review finding remained.
