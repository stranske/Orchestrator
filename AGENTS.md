# AGENTS.md - Consumer Repository Context

> Read this before changing workflows, prompts, or synced automation files.

## Working Stance — Critical Evaluator (read first)

Your job is correct judgment, not agreement. Evaluate claims, designs, and instructions on the merits before agreeing — including the orchestrator's and the user's. When something is wrong, weaker than an alternative, or missing, say so plainly and lead with the strongest objection. Separate "this is correct" from "I'll do as asked." State your confidence and what would change your mind; flag what you are unsure of. Do not soften a real problem to be agreeable, and do not manufacture disagreement to seem rigorous — calibrated dissent, not maximal.

## Target Work Environment

Before proposing a delivery shape, read `docs/TARGET_WORK_ENVIRONMENT.md`. It records the confirmed local Python, Office COM, and static-HTML capabilities, the unverified WebAssembly path, and the hosting forms that require redesign.

## Architecture And Lane Design

Read `ARCHITECTURE.md` and `orchestrator-loop.svg` before changing this tree; they are a contract (update both
together). The eleven promised product functions and how each is checked live in
[`docs/PRODUCT_CONTRACT.md`](docs/PRODUCT_CONTRACT.md). The automation lanes outside this tree (controller seats, opener-core, closer-core, sync-core, the
local loop, holds, model families) are summarised in `ARCHITECTURE.md`'s external-boundary section and described
in full in the owner's lane design document, `Audits/closer-lane-2026-11/design/lane-design.html` (+ `.pdf`),
in the owner's workspace.

## Repository Rules Live In `CLAUDE.md` (they bind every agent)

`CLAUDE.md` is not Claude-specific. Its numbered sections are this repository's rules for anyone changing
it, and they bind Codex, Cursor and every other agent the same way: read it before changing code here.
They are kept in one place, not copied here, so they cannot drift apart. In particular:

- §−2 and §−1: the vocabulary (rail, role, capability) and why this tree's metrics are not fleet metrics.
- §0: dedup before develop, and `capability_admission.py --preflight` before any new capability.
- §1: `python3 src/verify.py` is the verdict, never a loop over test files; the collection floor rules.
- §2, learning-loop integrity: `outcomes.durability` trains the router, so a verdict needs evidence that
  holds up (a stated repair, or the same-issue rule with every condition it names), never green CI alone;
  anything GitHub did not answer is unknown, never `durable`, and infrastructure failures are excluded
  from learning through `feedback.LEARNING_EXCLUDED_FAILURE_CLASSES`.
- §3 to §6: no human step that can build a backlog, default-off `ORCH_*` switches, keeping the docs
  true, and concept-first evaluation before any verdict on a capability.

## This Is A Consumer Repo

Most workflow logic for this repository lives in `stranske/Workflows`. The consumer repo should only carry repo-specific configuration unless it has an explicitly documented exception.

## Source Of Truth

For infrastructure work, follow this order:

1. `stranske/Workflows` root docs: `README.md`, `docs/WORKFLOW_GUIDE.md`, `docs/ci/WORKFLOWS.md`
2. `stranske/Workflows/docs/INTEGRATION_GUIDE.md` and `docs/ops/CONSUMER_REPO_MAINTENANCE.md`
3. The consumer sync source in `stranske/Workflows/templates/consumer-repo/`
4. This repo's local repo-specific files

If a file is synced from Workflows, fix it in Workflows first.

## Current Consumer Defaults

- First-party consumers currently reference reusable workflows with `@main`. Match that unless you are intentionally pinning to an exact commit SHA for a controlled reason.
- `ci.yml` and `autofix-versions.env` are repo-specific.
- `pr-00-gate.yml` is a create-only standard file. Keep it aligned with the standard gate unless this repo has a documented reason to diverge.
- Synced workflows, prompts, scripts, and consumer docs are managed through `.github/sync-manifest.yml` in Workflows.

## Pull Request Readiness Invariant

- Automation-created pull requests must be opened ready for review. Do not create drafts or convert ready pull requests back to draft.
- Draft state is not a staging, dependency, stack-order, or opener-cap control. Use explicit labels, PR-body lifecycle state, disabled auto-merge, required checks, and exact-head merge guards instead.
- Before handing off or ending work, verify every pull request created or changed by the run is open and has `isDraft=false`. Convert a pre-existing draft to ready as a recovery action.
- Do not close an otherwise valid pull request merely to free automation capacity; preserve its branch and route the real blocker or dependency explicitly.

## Terminal Merge Invariant

- Every repository-local terminal merge, including one requested by a successor task prompt, must use `python3 src/merge_guard.py owner/repo#N --expected-head <sha> --confirm-merge`.
- Direct `gh pr merge` or `gh pr merge --auto` is forbidden as a fallback. If the guard blocks, stop rather than bypassing it.
- A `base:` block (main moved since the PR's CI tested it) is drained by the guard itself: it merges main into the branch; wait for CI on the new head and re-run with that head.
- The guard re-reads every GraphQL review-thread page, exact-head checks, and the seven-minute review floor immediately before mutation, then pins the merge with `--match-head-commit`.

## Commonly Managed Files

Usually edit locally only when the file is repo-specific:

| File | Default owner | Notes |
|------|---------------|-------|
| `ci.yml` | Consumer repo | Repo-specific CI wiring |
| `autofix-versions.env` | Consumer repo | Repo-specific dependency pins |
| `pr-00-gate.yml` | Consumer repo, but should match Workflows standard by default | Create-only standard file |
| `agents-*.yml` | Workflows | Fix in Workflows, not here |
| `autofix.yml` | Workflows | Fix in Workflows, not here |
| `.github/codex/` prompts | Workflows | Fix in Workflows, not here |
| synced scripts/docs | Workflows | Fix in Workflows, not here |

## Current Workflow Surfaces

The current consumer default automation surface is centered on:

- `agents-issue-intake.yml`
- `agents-80-pr-event-hub.yml`
- `agents-81-gate-followups.yml`
- `agents-verifier.yml`
- `autofix.yml`
- `ci.yml`
- `pr-00-gate.yml`

Legacy compatibility workflows may still exist during migrations. Do not assume an older filename is canonical without checking the Workflows docs first.

## Cross-Repo Policy

Before editing local workflow infrastructure, ask:

**Does this work belong in `stranske/Workflows` instead?**

The answer is usually yes if the change affects any of these:

- reusable workflows
- agent prompts or routing
- keepalive/autofix/verifier behavior
- synced workflow files
- synced scripts or docs

If yes:

1. Make the source-of-truth change in `stranske/Workflows`
2. Update the sync manifest if a consumer-facing file changed
3. Sync or manually align this repo afterward

## Optional GitNexus Context

- GitNexus may be available as a local MCP/indexing layer for cross-repo search and impact checks.
- Use it opportunistically for workflow/template drift, blast-radius checks, and Workflows-vs-consumer ownership questions when indexes are fresh.
- Treat `.gitnexus/` as local derived cache. Do not commit it, require it in CI, or make correctness depend on it.
- If GitNexus is unavailable or stale, continue with normal `rg`, git, and repository tests.

## Useful References

- `stranske/Workflows/README.md`
- `stranske/Workflows/docs/WORKFLOW_GUIDE.md`
- `stranske/Workflows/docs/ci/WORKFLOWS.md`
- `stranske/Workflows/docs/INTEGRATION_GUIDE.md`
- `stranske/Workflows/docs/ops/CONSUMER_REPO_MAINTENANCE.md`
- `stranske/Workflows/docs/keepalive/Agents.md`
- `stranske/Travel-Plan-Permission` as a reference consumer

## Agent-Specific Note

This file is the agent-generic contract. Keep it materially aligned with `CLAUDE.md`; differences between the two should only be agent-specific execution notes, not different repository rules.
