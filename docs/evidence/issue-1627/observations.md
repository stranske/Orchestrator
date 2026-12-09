# Issue 1627 evidence

Checked 2026-12-09 UTC. Orchestrator #1578 was regenerated from the prior head `fd308189debdd53a446599fc4072a1fbf1a574d3` to `8ff7b5b087676ba5903f390d707feab14d1780a6`.

`gh run view 48139775972 -R stranske/Orchestrator --json headSha,conclusion,jobs` reports that exact head and overall conclusion `success`. The job `verify.py aggregate in the flat exec-mirror shape` concluded `success` at 2026-12-08T19:18:17Z. [CI run](https://github.com/stranske/Orchestrator/actions/runs/48139775972).

The completed sync-core round `20261209T033148Z`, recorded at 2026-12-09T03:35:55Z in `~/.codex/orchestrator/sync-core/rounds.jsonl`, classified `stranske/Orchestrator#1578` as `review-finding`, handed off to Workflows. Its reasons contain `1 unresolved review thread(s) on synced files` and do not contain the flat exec-mirror finding. This separate review finding is not evidence of full PR clearance.

The observations were collected using the issue's `gh run list`, `gh run view`, `gh pr view`, and `tail -n 10` commands. They are a point-in-time record, not a guarantee of later PR status.
