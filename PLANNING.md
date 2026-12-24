# Orchestrator — planning & remaining work

The local multi-agent orchestrator: Claude (rotatable) assesses each task and delegates the token-heavy
coding/reading to cheaper agents (cursor/vibe/gemini/codex/muse), then monitors, redirects, and **learns
from outcomes** which agent/strategy fits which work. Design docs: [`ORCHESTRATOR.md`](ORCHESTRATOR.md)
(operating manual), [`FEEDBACK_LOOP.md`](FEEDBACK_LOOP.md) (learning store), [`EVAL_AND_TESTING.md`](EVAL_AND_TESTING.md)
(research arm: when/who/intensity, dataset growth, testing system, feature recognition).

## Layout (read before moving anything)

- **`Code/Orchestrator/` (here, Dropbox)** — all CODE (`*.py`), DOCS (`*.md`), launchers (`*.sh`),
  `experiments/` (specs, eval outputs, diff patches, `hypotheses.json`, `features.json`), `data/`
  (`feedback-snapshot.json` — the reviewable copy of the dataset), this file.
- **`~/.codex/orchestrator/` (LOCAL disk, NOT Dropbox)** — `repos/` + `worktrees/` (git checkouts),
  `feedback/orchestrator.db` (live SQLite). **These cannot live on Dropbox**: it rejects
  `git worktree add` ("Operation not permitted") and deadlocks `git push` ("mmap"), and can corrupt a
  live SQLite file. Code defaults (`provision.LOCAL_RUNTIME`, `feedback.LOCAL_RUNTIME`) point here;
  override with `ORCH_LOCAL_RUNTIME` / `ORCH_REPOS_DIR` / `ORCH_WORKTREE_BASE` / `ORCH_FEEDBACK_DB`.
- Run `feedback.snapshot_json()` to refresh `data/feedback-snapshot.json` after meaningful runs.
- **Architecture is a contract**: [`ARCHITECTURE.md`](ARCHITECTURE.md) + `orchestrator-loop.svg` are the
  source of truth for the rails-vs-agent-roles taxonomy and the loop. Any change to the stages,
  components, the rail/role classification, the feedback surfaces, or the role registry (`roles.py`)
  MUST update both in the same change. Do not agentify the Decide-stage `router` selection — it's the
  learner's signal.

## Built + selftested modules

capacity · backlog · claims · provision · adapters · router (reads learned weights) · dispatcher
(records every decision) · feedback (store + Beta-Binomial learner + quality-magnitude + growth/prune +
snapshot) · exp_abcd (A/B/C/D + per-judge-randomized cross-eval + judgment ship-gate + synthesize) ·
research_scheduler (spare-capacity gate + info/cost knapsack + Top-Two variable-N + hypothesis registry) ·
strategy_experiment (guarded H4/H5 strategy experiment planner/prepare metadata) ·
features (rule-of-three ladder + reflection CLI) · adversarial (refute + minority-veto) · watch (stall/drift watcher) ·
redirect_policy · redirect_plan · local_verify · durability_sweep · relearn_report · periodic_report ·
dry_seam_audit ·
frontend_verify · testgen_gate · testgen_lane · epic_lane · codemod_lane · cross_repo_lane ·
runtime_ac · runtime_ac_gate · runtime_ac_panel · merge_guard · langsmith_pull · keepalive_outcomes ·
repo_knowledge ·
roles (route_role + RedirectAgent + PromptAgent + DecomposerAgent + TriageAgent + AdjudicatorAgent
shadow roles).

---

## Remaining elements — task list

### A. Data-gated (need accumulated experiment/outcome data first — expected to be a while)
These are designed; implementing them earlier than the data supports would be premature. Accumulate by
running experiments opportunistically (the research scheduler) and refreshing the snapshot.

- [ ] **Tune `PRIOR_STRENGTH` (k).** Observed at n=1: a single experiment flipped codex above claude for
      `implement` — too eager. Raise k (or make it task-type-specific) once enough outcomes exist to
      calibrate how fast evidence *should* overtake the prior. (feedback.py)
- [ ] **Human-calibration regression.** A small set of human spot-labels → regression bias-correction on
      the proxy scores. Needs human labels (none yet; the user reviews rarely by preference). (feedback.py)
      First wiring increment: `human_calibration.py` now parses structured human score anchors, joins them
      to evaluator proxy scores, fits a simple regression only after enough matched pairs exist, and is
      surfaced by `periodic_report.py` / `observability_dashboard.py`. The remaining work is to collect
      real human labels and compare raw vs calibrated proxy decisions before applying correction to
      learning.
- [ ] **Strategy-value learning (H4/H5).** Learn when multi-agent assignment (e.g. high+low pair + synthesis)
      beats a single agent despite the cost. Needs multi-agent experiments actually run. (research_scheduler +
      feedback: record strategy outcomes via `decomposition`)
      First runner increment: `strategy_experiment.py` now normalizes H4/H5 arms, expands strategy arms into
      the unique implementation-agent set for `exp_abcd`, writes durable `experiments/<exp_id>/strategy.json`
      metadata, and exposes a guarded active prepare command requiring `--prepare --confirm-strategy` plus
      `ORCH_STRATEGY_EXPERIMENT=1`. `research_scheduler.py` still refuses to auto-launch strategy arms from
      cron, but skipped H4/H5 diagnostics now include a concrete `strategy_experiment.py` planning command.
      Remaining work: run real guarded H4/H5 experiments, collect/evaluate/synthesize them, and record
      arm-level quality/cost outcomes before promoting/refuting the strategy hypotheses.
- [ ] **Promote/refute the seeded hypotheses** (H1–H5 in `experiments/hypotheses.json`) as evidence
      accumulates; update `status` open→accumulating→supported→refuted.
- [ ] **Meta-eval schema growth in practice.** Capture `evidence_gaps` during *real* evals, let recurring
      gaps drive `propose_evidence_changes` → `record_evidence_type`; prune dead evidence. Needs eval volume.
      First wiring increment: `exp_abcd.py evaluate` now asks cross-evaluators for `evidence_gaps` and
      records non-empty responses into `feedback.evidence_gaps`; the remaining work is to run enough real
      evals for recurrence proposals and pruning decisions to become meaningful.
      Second wiring increment: `evidence_schema.py` now clusters recurring free-text gaps into evidence-type
      candidates when exact string recurrence is too sparse, surfaces them in periodic/dashboard reports,
      and offers guarded approval via `--apply NAME --confirm-type NAME`. The remaining work is explicit
      type approval plus later influence/pruning once active types are cited.
      Third increment: the first five concrete clustered types were approved, `exp_abcd.py evaluate` and
      `runtime_ac_panel.py` now ask for `cited_evidence_types`, and active citations increment
      `evidence_types.influence`. Remaining work is to let real evaluator traffic cite or ignore those
      types, then prune stale uncited types after the review window.
      Follow-up 2026-06-23: the two remaining clustered proposal classes were approved with the guarded
      path: `documentation_help_evidence` (9 matching gaps) and `browse_dialog_evidence` (5 matching
      gaps). Live status is now `active evidence_types=7`, `open_gap_rows=122`,
      `clustered_proposal_count=0`, and `prune_candidate_count=0`; the item is back to waiting on real
      evaluator traffic to cite or ignore active types before pruning.


## Working cadence
The data-gated items (A) wait on accumulation — don't force them. Near-term: run experiments
opportunistically to grow the dataset, keep `data/feedback-snapshot.json` (available only on the
owner's machine) fresh, and revisit (A) when the numbers can actually support a decision.

Completed milestones, pre-cron design gates, and retired RedirectAgent/sync-bridge planning history: [`docs/archive/2026-12-24-planning-history.md`](docs/archive/2026-12-24-planning-history.md).
