# Orchestrator

A personal-scale multi-agent fleet controller. It coordinates subscription CLI coding agents
(Claude Code, OpenAI codex, Cursor, Gemini via Antigravity `agy`, Mistral `vibe` and Meta `muse`) across
~11 GitHub repos, routes work by **learned** per-agent×task-type weights under **expiring
subscription-quota windows**, runs continuous A/B/C experiments on real tasks, and feeds every
outcome back into a local SQLite "Brain." The 2026-07 field survey (six independent research
briefs under `Code/Audits/Orchestrator/2026-07-03-research/`) found no published equivalent of the
core combination: learned cross-vendor routing + drain-before-refresh quota economics + live
production duels.

> **Before changing anything, read [`CLAUDE.md`](CLAUDE.md).** This project's dominant failure mode
> is not bugs — it is **built-and-forgotten features**. Between 2026-07-03 and 2026-07-08, *six*
> fully-built subsystems were found dormant and activated (followup evaluation, adversarial gate,
> range-lane slot, ship-gate, redirect-corpus intake, and more). The dedup-before-develop check in
> CLAUDE.md exists to stop that recurring. The historical dormancy scan is
> `Code/Audits/Orchestrator/2026-07-08-dormancy-rescan.md`; current activation truth is generated
> from the local capability ledger with `python3 src/capabilities.py inventory`.

The existing codemod/range rails accept a versioned add-only gitignore campaign: format-validated
per-repo work orders, exact-target previews, guarded one-off dispatch, and attributed outcome
reporting. See [the campaign contract](docs/CODEMOD_CAMPAIGN.md).

Local infrastructure delegates default to `orch/` branches; product delegates retain agent
prefixes. See [branch overrides and stale-worktree recovery](docs/DELEGATE_PROVISIONING.md).

## How it runs (execution topology)

```
CANONICAL (edit here):  ~/Library/CloudStorage/Dropbox/Learning/Code/Orchestrator/
   └─ orch-sync-mirror.sh  (RUN AFTER EVERY EDIT) ──►  ~/.codex/orchestrator-mirror/  (exec mirror)
          why: launchd/cron get EPERM on CloudStorage paths; the schedule runs the mirror copy.
LAUNCHD:   com.stranske.orchestrator — hourly at :40 → mirror/orchestrate.sh --active
STATE:     ~/.codex/orchestrator/   (Brain DB feedback/orchestrator.db, repos/, worktrees/,
                                      capabilities.json, offloads/, agent-runtime/, experiments/,
                                      .last-*/.fail-* stamps)
HANDOFF:   ~/.codex/handoff/         (heartbeat orchestrator.json — legacy lanes yield to it;
                                      capacity.json, backlog.json, tick log orchestrator-cron.log)
LIVENESS:  the LAST block of a completed --active tick runs ~/.codex/bin/hc-ping.sh orchestrator;
           healthchecks.io alerts when those pings stop (hung tick, preflight ABORT, job unloaded).
           A no-op until HC_ORCHESTRATOR_URL is set in ~/.codex/handoff/healthchecks.env.
```

- **Shadow vs active.** `./orchestrate.sh` (no args) = SHADOW: capacity + discovery + a dry-run
  plan, prints what it *would* do, writes no heartbeat and dispatches nothing — safe to run
  anytime alongside the live fleet. `--active` (launchd only) ingests keepalive outcomes live and, since
  2026-09-03, dispatches nothing unless `ORCH_DISPATCH_LANE=1`: the tick's own dispatch lane made 14
  remote dispatches in 30 days and none was shown to be the labelled agent's work (the 5 credited
  merges were other lanes' work or empty; the 2 PRs closed unmerged were bootstraps whose agent round
  never completed; 7 labelled issues closed with no PR from the labelled agent, 4 of them delivered
  by codex keepalive or by hand; re-measured 2026-10-04 from keepalive's runner records) while
  keepalive ran 1,239 rounds without it, so claims and the
  heartbeat now run only when that flag is set. Since 2026-09-15 the same
  flag also gates backlog discovery and the issue-readiness cadence (119 shadow ticks had planned 0
  dispatches; the lanes read `capacity.json` and never `backlog.json`), the tick-phase consult is
  opt-in (`ORCH_TICK_PHASE_CONSULT=1`; 3,371 offers in eleven days that no agent answers), and the
  redirect sweep records no shadow corpus unless `ORCH_REDIRECT_SWEEP_RECORD_CORPUS=1` (202 gemini
  runs in eleven days, 0 applied). `capacity.py` still runs every tick: the lane relay reads it.
  Since 2026-09-15 the relay also asks `router.py --recommend-receiver implement`: the learned order
  is followed only with 20+ judged merges and a broke-later rate within 2 points of the default's,
  measured over merges judged since 2026-08-29, when the sweep began producing broke-later (older
  rows read "durable" because nothing looked); every verdict prints that population.
- **Editing safely.** Edit the canonical Dropbox copy, run `orch-sync-mirror.sh`, and confirm the
  mirror matches. A concurrent fleet tick writes only to worktrees and state — never to this
  canonical tree — so canonical edits are yours alone, but always re-sync so the schedule sees them.
- **Every module has a `--selftest`.** Run it after editing that module; it is one part of the suite
  alongside the pytest tree under `tests/`, and `python3 src/verify.py` is the single verdict counting
  both against `.verify-floor.json` (pytest `collected` exact and `passed + skipped` at or above the
  floor, plus skip ceilings across pytest, selftests, and gates). Add pytest tests in a `test_*.py`
  module under `tests/` (for example `tests/test_activation_audit_live_rows.py`), and add in-module
  checks to the module's `--selftest` (run with `python3 src/<module>.py --selftest`).
- **`python3 src/verify.py` is the whole verdict.** Real pytest plus every module selftest plus the five
  capability gates, judged on the COUNTS rather than exit codes, against a recorded floor in
  `.verify-floor.json`. It also bounds SKIPPING: a check needing something only a running instance
  has (the populated capability ledger, an installed agent CLI, `~/.codex/skills`) skips with the
  missing thing named — see `env_prereq.py` — and the floor file caps how many such skips are
  allowed, so quietly checking less is a red. Every skip and its reason is printed, so a green run
  always states what it did not check. On a machine with all prerequisites nothing skips at all.
  It checks the whole tree it runs in, so a PR's verdict is CI's run on the PR head, and CI runs it
  in TWO shapes: the checkout, and (the `exec-mirror` job, since 2026-10-04) the flat tree a sync
  ships, built by `scripts/build_exec_mirror.sh`, the one copy contract the owner's copier also
  calls, and judged by `scripts/verify_before_sync.sh` itself. A defect that exists only in the flat
  mirror therefore fails on its PR, not at the owner's sync. Since 2026-11-08 a sync deploys only
  a commit whose CI run is green, after a seconds-long check that the flat copy loads, and rolls
  back if the live path does not (CLAUDE.md §1; `docs/MIRROR_SYNC_PATCH.md`, "The verdict is
  CI's"). The whole-suite local run is now `orch-mirror-sync.sh --full-local-verify`: a run taken before the live mirror changes by
  `scripts/verify_before_sync.sh` in a scratch mirror; the wrapper then installs that exact verified
  snapshot instead of re-reading the mutable checkout (CLAUDE.md §1). That verdict judges the ledger
  the tree will run on: the tree's own first writing load runs on the scratch copy first, so a row
  the tree declares is registered there as it will be live, and a new declaration cannot block the
  sync that deploys it.
  A run judges a PRIVATE COPY of the ledger and the Brain, taken once when it starts, so it never
  queues behind the tick's ledger lock and the code under test cannot write production state. Its
  selftests run eight at a time, and the two gates that are test files report the verdicts pytest
  reached in the same run instead of re-running them. The summary's `state:` and `time:` lines say
  what the run used; `ORCH_VERIFY_LIVE_STATE=1` and `ORCH_VERIFY_JOBS=1` restore the old behaviour.
- **The remote Gate shards runtime checks without pretending subsets are coverage.**
  `pr-00-gate.yml` calls the fleet's shared Python CI for Ruff, Black, typing and the pytest
  matrix. Coverage is deliberately OFF on every Gate shard because each sees only one sixth of
  the suite. Whole-tree coverage comes from `ci.yml`'s `verify.py aggregate + combined coverage`
  job, which combines all shard, selftest and gate subprocess data; the Gate summary reads and
  validates that exact-head payload and trend. `typecheck-mypy` was historically OFF, annotated
  at the single place the toggles are computed with its
  BLOCKING and its DRAINABLE quantity — 604 mypy errors, drainable 0 per PR. `coverage` was the
  second OFF leg until 2026-08-23: its one startup error was not drainable from inside this repo at
  all, and it cleared when the named UPSTREAM drain landed (`stranske/Workflows#3202` made
  `--cov-config` conditional on the file existing). The annotation records how it drained rather
  than being deleted. `ruff.toml` pins the rule set so the Gate and Autofix apply the same one;
  before that they disagreed and Autofix rewrote the tree on every Gate failure. Recorded baseline, measurement commands and per-rule drains:
  `docs/CI_LINT_BASELINE.md`, regenerated with `python3 scripts/ci_lint_baseline.py`.
- **Activation is evidence-backed.** `features.py` describes reusable code maturity;
  `capabilities.py` is the activation authority. An `active` declaration must prove its matcher,
  invocation, artifact consumer, outcome sink, expiry, kill switch, and rollback. Each active tick
  validates the ledger and writes `capability-validation.json` plus `capability-inventory.md` under
  the local state directory.

Issue task-count delivery quality left the weekly switch review on 2026-11-28 with the retired
DecomposerAgent it existed to decide. By hand, `python3 src/issue_size_quality.py --json` prints
PASS, durability, broke-later and original verifier NON_PASS rates with sample counts, and persists
the two-week comparison under `$ORCH_STATE_DIR/capability-program/size-quality.json`. Missing samples stay unmeasured. It changes
no dispatch or lifecycle state. Redirect decomposition keeps the deterministic 2–3 slice brief and
names the DecomposerAgent's retirement as its reason.

The weekly switch review includes a read-only **value chain** for every live capability:
independently measured situation count beside production invocation, usable output,
accepted influence and graded outcome, with the first broken step named. Missing or
incomplete populations print `demand unmeasured`; a complete empty population prints
`demand 0`. The CLI counts fleet issue batches and task-heavy open issues from all
GitHub pages and reads persisted verifier disputes and influence edges from the
existing Brain. Newly evaluated advisor preconditions are retained in existing match
metadata; historical probes and cadence input counts without evidence stay unmeasured.
`input_off:ORCH_DISPATCH_LANE` names silence caused by a disabled input. This report
opens no gates. `ORCH_VALUE_CHAIN_MONITOR=0` disables its collection and section.
A row whose chain moved and then broke (used but not acted on, acted on with no outcome, or
outcomes with no success, each past a minimum count), and a lane hook whose invoke arm does no
better than its hold arm, becomes one non-blocking owner question about improving it
(`capability_improvement.py`, at most 2 a week, 7-day default "keep collecting"); the
session-start owner-question surface lists them first, briefed by
`docs/CAPABILITY_IMPROVE_PROCEDURE.md` (the weekly task that asked them unattended retired
2026-12-15). `ORCH_CAPABILITY_IMPROVE=0` turns
that off.
Run `python3 src/switch_review.py --json` for the durable `value_chain` section; the
existing weekly cadence writes it into `switch-review.json`. The declaration is
registered by that production caller, with a heartbeat on the executed path, and is
offered at `tick` and `rail-exercise:audit`. Source deployment remains manual.
The weekly switch review also raises owner questions (`--raise`) since 2026-12-06 (owner
decision; `orchestrate.sh` exports `ORCH_SWITCH_REVIEW=1`, `=0` turns it off). It asks only when a
question can change something — an ON switch whose capability is idle, a held switch whose
switch-on criterion reads met or possibly met, or a held switch whose criterion has not been
evaluated (a recorded decision or an operator policy), considered again once per
`CRITERION_REVISIT_DAYS` (90) — through the non-blocking owner-question protocol, so silence
never blocks. `feedback.record_owner_question` keeps one row per question text and scope while
it is open or answered, so each revisit question names its window
(`switch_review.revisit_window_start`): an answered decision is asked again in the next window
rather than deduplicated forever.

## Important functionality (what actually runs, grouped by job)

Local `dispatcher.py delegate --review-loop` adds an independent review after the
implementation writer exits. It checks local claims and every native reservation
across PR heads, reviews the issue's Tasks/Acceptance Criteria and gate-clearing
paths, and publishes the verdict as an exact-head GitHub status. `FIX-FIRST`
returns verbatim findings to the same implementer for at most three reviews and
two repair dispatches. The loop never merges; ordinary checks and review gates
still apply. Brain `review_rounds` feed the first-pass share in `switch_review.py`.
An unavailable review or unknown writer remains ineligible, with an explicit
status and reason. The existing merge guard also reads the launch's opt-in and
exact PR/head evidence from the Brain, so a missing PR marker or failed status
publication cannot turn into approval. Omit `--review-loop` for future launches
to disable this optional step; it does not waive a previously opted-in PR's gate.

The **rail contracts** (`tests/rail_exercises/`) run in CI on every PR (`tests/test_rail_contracts.py`, owner decision 2026-12-20): every contract's pass arm must pass and its deliberate break must be caught. The weekly **rail exercise cadence** that ran them on the deployed mirror is retired (its failures reached no consumer: 9 red weeks, nothing acted; `ORCH_RAIL_EXERCISE_CADENCE=1` lifts the step). Run by hand, `rail_exercise.py` still reports every pass, failed counterexample, and named skip in `rail-exercise-report.json`, and records zero-weight `fixture_observed` verdicts separately from production usefulness only when `ORCH_RAIL_EXERCISE_RECORD=1` explicitly arms it.

Historical rail-exercise verdicts can be reclassified with
`python3 src/capability_propensity.py migrate-fixture-provenance --ledger /path/to/capabilities.json`.
The command prints changed/left counts and appends corrections without deleting prior evidence;
repeating it adds nothing. `capabilities.py usage` reports production useful outcomes and fixture
passes separately. Passing a fixture never raises a capability's recommendation weight.

Verdicts (ACTIVE / gated / CLI-only) reflect the 2026-07-08 dormancy re-scan; re-run that scan to
refresh. "Gated" = code is live but a default-OFF `ORCH_*` flag holds it back — an intentional
safety switch, not dead code.

### Opener triage shadow

`triage_shadow.py` extends the existing TriageAgent role. Each active cycle reads
priority-labelled issues across the sixteen supported repos, excludes current
scoped holds and open PR linkages, and records the model's top three beside the
opener's priority/oldest rule. Fresh ranking data can be consumed through
`--consume --candidates <targets.json>` behind `ORCH_TRIAGE_CONSUME` (default
off), after 20 valid live cycles and within 7200 seconds. Every current
candidate stays visible; router selection and worker dispatch remain unchanged.
`--backfill` links consumed picks only to completed downstream runs through
version-exact Brain edges, and reports unmatched picks after 48 hours.
External opener wiring and activation remain a post-merge program step.
`ORCH_TRIAGE_SHADOW=0` disables this observation. Search or linkage failures are
UNKNOWN and spend no role invocation. Proposal replay is labelled and never
scored as a production comparison. The weekly switch review prints both arms'
merged-and-durable rates with their judged denominators; pending durability is
unmeasured. Repeated candidate cycles are observations, not independent tasks.

`python3 src/triage_shadow.py --backfill` also resolves the *current* ungraded
triage disagreement population with the existing outcome attribution guards.
The issue's historical count is not a target count: migrations and intervening
delivery can change it. Rejected edges stay rejected; a merge records pending
durability, and unavailable GitHub evidence stays pending. This observes local
state and uses read-only GitHub calls; it never labels, claims or delegates work.
The model role uses the existing read-only offload transport and a private cwd.

Keepalive ingest executes existing issue-derived shadow specs only with `ORCH_RUN_RUNTIME_AC=1`,
on private exact-head detached checkouts shared with the panel provisioning rail. The per-ingest
`MAX_RUNTIME_AC_SHADOW_EXECUTIONS=3` bound includes failed provisioning; excess specs remain
planned with `shadow_execution_budget`. `runtime_ac_checkout_failures` and per-target
`runtime_ac_checkout_errors` distinguish checkout/cleanup failures from disabled execution.
Disposable trees are removed after each observation. Command checks retain their separate
`ORCH_RUNTIME_AC_ALLOW_COMMANDS` opt-in (default OFF), with one exception since 2026-12-10: a check
that is exactly the shape `author_issue_spec` builds (`python3 -m pytest -p no:cov <one tests/ node>`)
is admitted with that flag OFF; `ORCH_RUNTIME_AC_PYTEST_NODES=0` is its kill switch. Shadow checks run
in the repository's own venv (the post-merge resolver; `shadow_environment_unavailable` when it
cannot be built), and a pytest exit 2/4/5 reads "could not run", never FAIL. Shadow verdicts never
write outcomes or enforce merges.
The post-merge recheck in the durability sweep runs command checks by default, because its purpose
is the issue's named test on the merged tip; `ORCH_RUNTIME_AC_POST_MERGE_COMMANDS=0` is its own kill
switch. An UNRUNNABLE recheck carries its reason (`commands_disabled`, `manual_only`, `tool_error`,
`hollow_break`, `incomplete`), the weekly line prints `passed` and the reasons, and only a cause in
the spec or the delivery is commented on the issue: `manual_only` in one line, `hollow_break` with
its transcript; runner-side causes are recorded and never commented.
Live execution is observable only after the normal manual mirror sync.

### The tick (hourly `orchestrate.sh --active`)
1. **capacity.py** — per-seat budget/policy across 5h + weekly quota windows (steady/reserve/drain),
   plus two **dispatchability gates that run before any budget math**: a seat sheds if its CLI
   cannot authenticate (`unavailable_auth_failed`) or if a pinned model in any tier is not in the
   CLI's own catalog (`unavailable_model_unresolved`). Both fail SAFE — an unrunnable check is
   UNKNOWN and never sheds a working seat. Added 2026-08-08 after a rotted gemini model pin made
   every dispatch exit 1 while this file still reported `ok` with full headroom.
2. **backlog.py** — discovers actionable issues/PRs across the fleet from GitHub labels.
3. **router.py** — ranks agents per task: capacity tier → learned route weights → **continuous
   drain urgency** (unused expiring quota reads cheaper). Exploration (ε of picks) runs one of two
   arms, ε-greedy (least-observed same-tier challenger) or Thompson-hybrid (posterior sample),
   chosen by `ORCH_EXPLORATION_MODE`. The default is ε-greedy. A `balanced` trial of both arms ran from
   2026-12-08 and ended by owner decision on 2026-12-22: Thompson-hybrid did not win the offline
   replay and is retired (`capabilities.DECLARED_RETIREMENTS`). Unset, the router keeps ε-greedy; an unknown value warns and keeps ε-greedy.
   Exploitation picks are unchanged by the mode. The 2026-08-22 review that kept ε-greedy counted an
   older population; on 2026-12-07 the lane starts had recorded 1 exploration run (#1609).
   `capability_recurrence_check._check_thompson` runs the review weekly and reports its verdict.
4. **tick.py → dispatcher.py** — claims a target (claims.py: atomic, live-pid-guarded, reap-grace +
   reap-mutex), spawns the agent in an isolated worktree with a kill-proof done-marker, releases on
   exit. Closer items are set aside unexamined: discovery lists only PRs already in the agent
   pipeline, which the dispatcher never re-delegates. Their review hooks run at the decision they
   face, the terminal merge (`merge_guard.py`): the runtime-AC gate, and for a high-stakes PR the
   **adversarial.py** refute-mode panel, advisory and judged once per exact head: on by default since
   2026-10-12 (`ORCH_RUN_ADVERSARIAL_REVIEW=0` is the kill switch), run detached after the merge by one
   router-chosen reviewer that did not write the change, filing a follow-up issue on BLOCKED. A
   merge path that did not ask for the panel gets one from the hourly **adversarial_sweep.py**.
5. **exp_abcd.py followup** — collects + cross-evaluates finished A/B/C experiments (nothing used to;
   this drained a 249-experiment backlog in July 2026), records objective anchors, and resumes the
   `synthesis_promotion.py` lifecycle. Useful syntheses must complete, pass scope/secret/local
   deliberate-break/runtime-AC/repo gates, and compile one local canonical delivery candidate before
   the daily ship-gate stamps. The harness never publishes or auto-merges. Arm/member/profile identity is exact, so the same provider can occupy
   multiple model or strategy arms without artifact collisions or evaluator ambiguity.
   Since 2026-12-06 the experiment producer also fields a paired-agent strategy arm (incumbent
   implements, challenger reviews) on every implement subject with two distinct single arms (half until 2026-12-23); `ORCH_STRATEGY_EXPERIMENT`
   is no longer default-OFF: `orchestrate.sh` exports it `=1`, and `=0` turns it off.
6. **range_lane_rollout.py** — its daily slot was RETIRED on 2026-12-23 (owner decision,
   `capabilities.DECLARED_RETIREMENTS`); the module stays as the launcher the codemod-campaign trial
   below uses. As built: a daily slot that exercises the specialized lanes (testgen/epic/codemod/
   cross_repo/runtime_ac). Live dispatch (max 1/day) ran in the active tick from 2026-12-06 to 2026-12-23
   (`ORCH_RANGE_LANE_ROLLOUT=1` restores the step). Its population is opener-core's
   range-typed target records beside the backlog; it takes only a record the opener judged
   startable and has not started (`ready`, under 24 h, issue open and unheld), through the router's
   per-target claim that opener-core honours, and prints population, opener-owned and drainable
   counts together. An unreadable or stale (over 2 h) opener journal is a named block.
   Since 2026-12-13 the slot also runs on its SITUATION, not only daily: every active tick reads
   `range_lane_rollout.py --due` (local files only) and runs the rollout when a fresh range-typed
   `ready` record exists and the slot has not dispatched in 24 h (`SLOT_DISPATCH_INTERVAL_S`, one
   stamp). The opener leaves such a record only while its cap is full (waits of 77-944 min), which
   a once-a-day run met by chance only. A record the opener holds one round for triage is never
   taken. The tick prints `range slot: ready N, last dispatch ...: due|not due` every pass.
   **Codemod-campaign paired trial** (owner decision 2026-12-09, `campaign_trial.py`): inside
   each opener-core round, before any candidate is handled, a detector finds a fleet campaign
   (one title in >= 3 fleet repos within 72 h), splits its repos 50/50 by a seeded draw, claims
   the range half and runs the range lane for it; the usual half goes the usual route. This
   scoped enablement is the trial's own and does not read `ORCH_RANGE_LANE_ROLLOUT`. On by
   default where opener-core's `config.json` sets `campaign_trial`; `ORCH_CAMPAIGN_TRIAL=0` or
   `$ORCH_STATE_DIR/campaign-trial/off` turns it off and releases every claim. Read:
   `python3 src/campaign_trial.py read`.
7. **runtime_ac_flow_monitor.py** — daily read-only monitor over structured gate events. Its
   denominator is required active closer gates, never generic closer traffic; the legacy cron log is
   archival-only. Runtime AC is a hard opt-in machine gate for labeled/spec-backed closer work:
   active progression requires a target-exact spec, `ORCH_RUN_RUNTIME_AC=1`, and `PASS`. The separate
   adversarial reviewer panel remains advisory.
   New linked keepalive PRs get an unattended issue-derived shadow spec at the existing
   `keepalive_outcomes.py` ingest edge. Shadow specs carry confidence and retain unencodable
   tasks as manual checks; they do not implicitly opt a PR into the hard merge gate. Named
   pytest checks exclude coverage options. Weekly switch review reports authored/executed PRs,
   would-FAILs, and the named false-FAIL audit sample, with missing execution/audits unmeasured.
8. **issue_readiness.py** — daily cadence step that decides which open issues the fleet may work,
   removing the owner from the ready-label queue. Four verdicts (auto_ready / owner_review /
   needs_specification / not_opener_work); only risk-labelled AND actionable issues reach the owner,
   via a non-blocking `feedback.owner_questions` entry that auto-ratifies to *proceed* at expiry so
   nothing can latch. Retired by default since 2026-09-15 with the tick's own dispatch lane: the
   `retired` field on its `cadence_registry.py` row names the flags that bring it back, and the
   tick prints a `[retired]` line each run it skips the step. When it runs, the assessment is
   read-only and label writes are gated behind `ORCH_ISSUE_AUTOREADY`. The report states its own
   attention cost each run (measured 2026-08-18:
   well under the weekly attention budget (LOCAL_POLICY.md)), so a drift in the issue mix surfaces instead of
   quietly growing.
9. **redirect_apply.py** — the consumer `redirect_plan.apply_plan` never had. Daily and local (no
   gh). `--link-outcomes` is ALWAYS ON and mutates nothing: for every redirect role run whose
   stamped dispatch reached a terminal outcome it appends the corpus outcome link, which is what
   makes `synced_role_outcomes` climb with no owner in the loop (the manual `link-outcome` design
   produced 5 links in ~2 months). `--apply` is DEFAULT OFF behind `ORCH_REDIRECT_APPLY_BOOTSTRAP`;
   armed, it applies at most one *authorised* plan per day, only on a lane SHOWN NOT LIVE — a dead
   pid, or, for a keepalive lane (which has no pid), the supervisor's own report that it is stalled —
   so no kill ever runs and the apply reduces to release-claim + delegate, which the rails already
   do to a dead stalled lane. It refuses a lane of unknown liveness, a foreign claim and an
   un-stamped plan, and it disarms itself the moment the Stage-2 deficits close. Its candidates are
   the keepalive supervisor's LATEST stage-2 plan, screened for free before any offload (not live,
   not recommended wait/collect, not already judged on identical input), at most 3 role runs per
   day; every run prints offloads spent beside the candidates that could still be authorised, and
   `--status` prints that drainable count beside the gate's deficits. (Until 2026-10-02 it judged
   every report file ever written — 759 offloads, 30 closed PRs, all `wait`.) The supervisor's
   stage-2 planner applies the same lane screen (`redirect_apply.lane_refusals`) before it asks for
   a recording, so a lane the screen refuses is listed as `lane_refused` with its reasons rather
   than raising the dashboard's `stage2_live_candidates` warn. It exists because
   that gate is a structural deadlock: `synced_role_outcomes` counts only applied advice, so the gate
   authorising apply required ten applied outcomes. The machine-checkable arming condition lives in
   `capability_recurrence_check.SWITCH_ON_CRITERIA`, not in anyone's judgement.
10. **research_scheduler.py + research_subjects.py** — opportunistic acquisition uses only capacity
   left after production/range reservation. A durable target/task/spec/base/arm fingerprint blocks
   active, cooldown, per-subject, and global unevaluated duplicates; repeated runs on one subject
   sum to one effective learner observation.

11. **evidence_acquisition.py** — RETIRED on 2026-12-23 (owner decision; it never routed any work, and
   `ORCH_EVIDENCE_ACQUISITION=1` restores the step). As built: a daily lane that acts on `capabilities.unblock()`, which named the
   capabilities whose only blocker is missing evidence while nothing consumed the list. Bounded by
   construction: one feed per cycle and three items per capability
   (`ORCH_EVIDENCE_ACQUISITION_MAX_FEEDS` / `_MAX_ITEMS`). Live from 2026-12-06 to
   2026-12-23: the tick passes the backlog as candidates
   when a capability is feedable, and `range_lane_rollout.py --evidence-plan` acts on the `routed`
   targets first, tagging the launched run `evidence-acquisition` so its outcome comes back as an
   edge. The rail itself dispatches nothing. Every capability short of its threshold is named with
   its bucket (feedable / held by failures / unacquirable / held by switch). A capability held by a
   documented default-off switch is never fed: feeding one manufactures work it cannot execute, so
   the durable reuse its own gate needs could never be produced and it would be fed again every
   cycle forever. Reports the blocking AND drainable quantities on one line
   (`short 7 / held 7 / feedable 0 / capped 1 / candidates unread / fed 0 / routed 0`), so "nothing to
   feed" and "blocked from feeding"
   are distinguishable instead of a shared silence.
### The Brain (feedback.py, SQLite at ~/.codex/orchestrator/feedback/orchestrator.db)
- **Capability attribution at dispatch** — a run is tagged with the infrastructure capabilities it
  actually exercises (`dispatcher._exercised_capability_ids`: the gemini adapter path for
  `agy-runtime-isolation`, an actual Thompson challenger choice for `thompson-hybrid-routing`;
  range-lane assignments tag themselves before dispatch; a role run tags `offload` when a
  `backend_run_id` shows one produced its proposal). Each condition is the same one the capability's
  own heartbeat fires on — never an entrypoint-string guess, which
  `capability_outcome_bridge` refuses by design. `capability_outcome_bridge` then turns those edges
  into ledger outcome heartbeats, so a capability records not just that it RAN but how the work
  turned out. Its `run_tagged` resolver was dead code until 2026-08-21 (it read a column that does
  not exist), and its edge repairs now run before the heartbeat pass rather than a cycle behind it.
- **Lane verdicts can name the fleet PR they influenced.** When an opener or closer records a
  `capability_propensity.py trigger` or `useful` verdict for a PR, pass
  `--deliverable owner/repo#N`. The verdict stores that exact PR key and the capability version at
  recording time. The outcome bridge joins only positive, structured `useful:` verdicts to
  `source='keepalive'` runs with the same target, then writes one versioned influence edge per
  capability/version/run. Prose mentions, negative verdicts, missing versions and runs without a
  completion event produce no edge. Historical prose remains unjoined. `capabilities.py usage`
  shows `fleet_edges` as an all-time edge count; it is not a count of independent successes.
- **The tick consults the front door, and records whether a capability helped**
  (`capability_propensity.py tick-evidence`, every tick, below `ORCH-ANCHOR: heartbeat-export` and
  below the four steps it grades). `capability_advisor.advise()` and the `invocation`/`outcome`
  recording edges both existed and had no production caller, which is why the propensity report
  printed PRIOR-ONLY on every run: a measurement with no producer. For the four capabilities bound
  to the `tick` surface it now consults the advisor and, for the ones
  `capabilities.is_observer()` confirms, records an **output-change verdict**: an observer HELPED
  when its report's finding set changed since its own previous run (a defect newly reported, a
  regression flagged, a switch verdict that moved, a finding resolved) and did NOT help when it
  re-emitted an identical set — silence is not usefulness. Never a delivery verdict, which a report
  can never earn. Two independent bounds stop 24 runs/day becoming 96 unearned data points: the
  experiment id is scoped to the UTC day (so the ledger idempotency keys admit at most one verdict
  per capability per day), and a verdict additionally requires that capability's own cadence
  artifact to have been regenerated, which bounds the graded rate to ~1.3/day. The finding
  projection keeps identity and verdict fields only — `overdue`'s `silent_days` rises daily on its
  own, and hashing a row whole would score the monitor "useful" on every run it will ever make.
  Kill switch: `ORCH_TICK_EVIDENCE_DISABLED=1`, or `ORCH_DISABLE_STEPS=tick-capability-evidence`.
- **A usefulness verdict carries its PROVENANCE, and the posterior is weighted by it**
  (`capability_propensity.VERDICT_PROVENANCE`, 2026-08-23). The first real corpus was 12 verdicts,
  11 useful — every one **self-assessed by the agent that chose to use the capability**, from three
  audits by the same model under near-identical instructions. Selection bias on top of correlated
  arms, which `CLAUDE.md` §2 forbids counting as independent evidence. So a verdict is classified
  `outcome_corroborated` / `defect_found` (1.0, and **refused** without `corroboration` naming the
  outcome), `machine_observed` (0.6 — the tick's code-computed finding-set diff) or `self_reported`
  (0.25, the honest default for any unlabelled row); verdicts are grouped by
  `(judge arm, provenance)` and each group totals 1.0 however many it holds, reusing the same
  reciprocal `relearn_quality` applies to research arms via
  `research_subjects.reciprocal_evidence_weights`. Down-weighted, never banned — self-assessment is
  the only signal most capabilities have. Every surface states the mix: `propensity()` and `rank()`
  hand the caller the provenance mix, independent-arm count and self-reported share beside the
  number, and the report headline now reads *12 verdicts, 12 self_reported, 0 outcome-derived*, with
  the three capabilities that had shown 0.800 showing 0.556.
- **The repair channel — the loop's third action** (`capability_propensity.propose_repair`,
  `record_repair`, 2026-08-23). Promote and demote were the only two actions, so the loop could not
  represent *"this capability is worth having and is broken"* — and demoting such a capability
  silences the thing that should be fixed. Live case: `repo-playbook` at one useful and one
  not-useful verdict, where the audit documented that its useful content is gated behind
  `task_type: implement/testgen/mechanical`, so a `review` consult gets 308 characters with one
  factually wrong clause. Fed by `not_useful` verdicts **with their evidence carried forward** (a
  proposal without the words is a flag) and by the declines whose kind indicates a defect —
  `repairable` is a second property of `DECLINE_KINDS`, declared once beside `demotable`:
  `wrong_match` and `precondition_unmet` yes, `no_landing_zone` explicitly no (nobody's fault, the
  capability is working), `scope_too_small` no (its fix *is* the demotion path). `precondition_unmet`
  is the pair that proves the two properties are independent: not demotable, so before this it had no
  action at all. **Report-only, never applied, and it queues nothing for anyone** — 13 rows in a
  report the cadence step already writes, 0 minutes/week. The drain is `record_repair` (an action,
  not the calendar), and every proposal prints its measuring, blocking and drainable counts together.
- **A defect found is recordable, and the finder may be a capability OR a surface**
  (`capability_propensity.record_find`, `binding_quality`, 2026-08-23). Instrumented work found seven
  defects in this system's own code; two were attributable to a capability and recorded, and the
  other five were found by the **process** — an audit noticing that a suppressed surface still
  offered capabilities, an agent finding a branch of this module that recorded nothing — so they had
  no capability to attribute to and became PRs and prose. A capability-attributed find now feeds that
  capability's usefulness at `defect_found` provenance (an outcome, not an opinion, with the artifact
  as its corroboration); a surface-attributed find feeds **binding quality**, which had nowhere to
  live. No new store and no new event type: a find rides a `match` event tagged
  `source=capability_find` with a `find:` ref rather than an `advice:` one, so `experiments()` /
  `usefulness()` / `propensity()` cannot see it — structurally, not by convention. `defect` and
  `artifact` are both required (a claimed find with no artifact is worth nothing), and the
  correlated-arm discount is the real guard: ten artifact-backed finds from one judge arm are still
  one observation, so volume cannot inflate a capability and only an independent arm moves it.
- **The tick is sub-surfaced by phase, and every phase has a caller**
  (`capability_advisor.py --consult-tick-phases`, every tick, immediately below the step above at
  `ORCH-ANCHOR: tick-phase-consult`). 18 of the 43 capabilities live on this tick, and binding all
  18 to one `tick` surface would recreate inside the tick the too-many-tools problem the binding
  exists to remove. So the tick declares five phases — `tick:capacity`, `tick:dispatch`,
  `tick:experiments`, `tick:redirect`, `tick:learning`, named from `orchestrate.sh`'s own
  "capacity -> discover -> plan -> dispatch" line and its `--- Learning cadence ---` /
  `[cadence] redirect ...` / `[cadence] experiment follow-up` blocks — and each resolves to 6-8
  capabilities instead of 18. Fourteen capabilities that no surface could offer are now offered
  where they actually run. The step writes ONLY advisory `match` events and no verdict of any kind,
  so the ~1.3 verdicts/day above is unchanged: the consult text is stable per (surface, UTC day) and
  the match heartbeat is idempotent on its digest, which bounds the whole addition to 34 events on
  the first tick of each day and zero on the other 23. Fails open per phase, always exits 0. Kill
  switch: `ORCH_DISABLE_STEPS=tick-phase-consult`.
- **The `ci` surface binds nothing, deliberately.** Three capabilities were declared for a `ci`
  surface no caller ever reached — the same defect as no binding at all. This entry used to say
  `verify.py` now consults as that surface; that consult was never committed (corrected
  2026-09-23). `ci` is declared `NO_BINDING` in `capability_advisor.SURFACE_BINDINGS`, whose
  entry records why and is the one to restore if a CI-side consult is ever added.
- **`gate_blocks_execution`** — an opt-in capability declaration for the case where a switch blocks
  the code path that would produce an outcome (Thompson never chooses while the mode is
  epsilon-greedy; range-lane's heartbeats sit on the live-apply branch). Those read
  `deliberately_gated` instead of accruing a permanent "fix outcome linkage" instruction they
  cannot act on. Deliberately opt-in: 16 of 39 capabilities carry a `gate_reason`, so reordering the
  checks for everyone would have hidden real gaps. issue-readiness does not declare it, by design:
  its gate covered only label writes, and now that the whole step is retired by default the
  `classify_liveness` comment says why it still stays out.
- **runs / execution_attempts / outcomes / costs / route_weights / evaluations_v2** — decisions,
  causally scoped worker/evaluator/verifier attempts, exact experiment identities, and results.
  Generic trace models and legacy `runs.model` tags never resolve worker identity; unresolved rows
  remain usable for agent-level learning without contaminating exact-model evidence.
- **Structured runtime-AC gate events** — `runtime_ac_gate.py` records required/planned/missing,
  skipped/error, executed verdict, exact target/spec/hash, closer/verifier joins, and downstream
  outcome linkage in the existing `completion_events` plane. Range-lane specs are installed only by
  `runtime_ac_gate.py --materialize-range-spec <artifact> --target owner/repo#N`; cross-target or
  invalid artifacts terminate as non-installed evidence instead of becoming gate inputs.
  Durability sweep rechecks existing specs on exact merge commits (three per sweep) and
  reports rechecked/failed/reopened/unrunnable counts. FAIL comments its transcript and
  reopens only with default-OFF `ORCH_RUNTIME_AC_REOPEN=1`, expiring after 2026-10-27;
  unset the flag to roll back. UNRUNNABLE never reopens. Existing execution switches apply.

- **Verified synthesis delivery lifecycle** — each evaluated experiment can persist
  `synthesis-promotion.json` through `evaluated → synth_running → synth_complete → synth_verified →
  candidate_ready → delegated_or_pr → merged → durable`, with discarded/reverted work retired.
  These subordinate phases derive canonical capability states; they do not create a second lifecycle
  enum. `exp_abcd.py followup` reconciles/resumes them exactly once. Candidate bodies use the canonical
  agent issue sections and preserve experiment/arm/member/evaluator/profile/synthesis/capacity and
  accepted influence lineage. An explicit external delivery link hands authority to Workflows
  auto-pilot/Keepalive; no `gh`, push, publication, or merge path exists in the promotion module.
- **relearn_report.py** (weekly) re-estimates versioned route weights: Beta-Binomial posteriors
  with recency decay, cost/effort imputation (missing telemetry never reads as free — the cost
  plane is repaired), and **Bradley-Terry warm-starts** blended from the A/B/C duel data. Since
  2026-09-22 every agent's cost sits on **one scale** (`feedback.COST_SCALE`, list-price USD): a cost
  is MEASURED only from a source that prices the whole run (`COMPLETE_COST_SOURCES`, ccusage session
  totals) and only when such rows cover at least `MIN_COST_COVERAGE` of the agent's telemetry-eligible
  runs; a LangSmith trace (one call) or a ledger row (latency only) is a partial number and reads as
  UNMEASURED, imputed from the measured cells of its own task-type row. A priced cost subsumes the
  flat token term, and the cost penalty is charged in row units (dollars over the row's mean measured
  cost) so the tuned `LAMBDA_COST` keeps its meaning when the currency changes — the first honest
  preview read codex implement at $18.64 a run against v65's $0.32. The rationale carries
  `cost_scale= cost_cov= tokens_term= cost_units=` and the weekly report prints each agent's verdict. Since
  2026-09-21 the learners read the fleet's keepalive outcomes (`assignment` `assigned`/`none`) as
  well as the tool's own `experimental` rows, under the broke-later detection floor of 2026-08-29
  the receiver rail already uses; an agent whose costed runs report implausibly few tokens has its
  cost and tokens imputed rather than read as cheap. Every rationale records `population=`,
  `fleet_rows=`, `pre_detection_skipped=` and `telemetry=`. `ORCH_RELEARN_FLEET_ROWS=0` restores
  the experimental-only population.
- **route_weights_export.py** (daily) writes a thresholded latest-version routing snapshot for
  Workflows to fetch fail-open; reserve seats are isolated. Schema stays
  `orchestrator.route-weights/v1`; an additive `capacity_schema`
  (`orchestrator.route-weights-capacity/v1`) plus per-agent `capacity` block
  (`state` / `window` / `observed_at` from a fresh `capacity.build()`) lets hosted
  consumers avoid shed seats. The cadence passes `--publish` (owner decision 2026-09-21)
  and the script publishes to `exports/route-weights` only when `ORCH_ROUTE_WEIGHTS_PUBLISH=1` is
  set and the remote artifact would change (including a capacity `state`/`window` flip, not
  `observed_at` alone); unset, it stays a shadow local artifact. Every run logs
  `db=<resolved path> source_version=<n>`. DB precedence is `--feedback-db`,
  `ORCH_FEEDBACK_DB`, `ORCH_LOCAL_RUNTIME/feedback/orchestrator.db`, then
  `ORCH_STATE_DIR/feedback/orchestrator.db`, otherwise feedback.py's shared default
  (`~/.codex/orchestrator/feedback/orchestrator.db`). Learner and exporter share instance selection;
  `--state-dir` selects only shadow output and diagnostics. Export reads never create/migrate a DB.
  Version zero/invalid and all-false evidence always refuse publication, including with
  `--allow-evidence-regression`. Per-task evidence loss requires this explicit override regardless
  of elapsed time. `route-weights-regression-hold.json` records refusal diagnostics; recovery or
  an explicit partial override clears it. Capacity-only changes with identical `task_types`
  publish with that evidence unchanged. Refusals print `regressing_tasks`, infinite `drainable_in`
  and the required flag for partial loss. Publish commits record resolved DB, version and identity.
- **judge_reliability.py** — leave-one-out consensus weights per judge (de-saturated so real error
  spread maps to real weight spread); **human_calibration.py** + **objective_anchor.py** supply
  machine ground-truth anchors (no owner code-review required — see CLAUDE.md).
- **Two-tier outcomes**: signal-killed/infra failures are classified `transient_infra` and excluded
  from learning, so environment noise never trains as agent incapability. Since 2026-10-04 that
  includes a run the provider refused before any work, read only from codex's own `turn.failed`
  event; a text-only log is unknown and left as recorded. A signal death is read from the run's done
  marker only when the marker says its rc is the agent's (`rc_of`): until 2026-10-04 the dispatch
  wrapper recorded its claim release's exit status there, and now records it beside the agent's as
  `release_rc`. The release and the completion step after it were the SIGKILLed steps: whenever the
  launcher's environment made the wrapper's login profile resolve `python3` to an unsigned 2016
  interpreter (every launch from a Codex Desktop command environment). Since 2026-10-05 both run
  under the dispatcher's own interpreter.
- **Independent-subject weighting**: explicitly linked research repetitions are down-weighted by
  `(agent, subject_family)` before posterior updates; legacy rows keep agent-level value without
  receiving invented subject provenance.
- **Execution profiles**: `execution_profiles.py` keeps provider capacity pools separate from
  model/profile identity. Production pins follow `src/model_table.py` (the shared Workflows table): GPT-6 Luna for cheap
  work, GPT-6.1 Terra for the mid tier, GPT-6.2 Sol for full and GPT-6.3 Astra for frontier work;
  the Codex fallback is GPT-6.1 Terra, and GPT-6.2 Sol for the mid tier (2026-12-06, Workflows#5356:
  GPT-5.6 Terra and Sol retire 2026-12-23). The local
  The migration's local `codex-cli 0.158.0` accepted this model-pin form; the installed global
  runner is now `0.160.0` and is used when the app bundle has no binary. Superseded Sol/Luna
  profiles remain explicit trial and
  historical identities, but automatic and learned selection excludes them. Profile routing is
  fail-closed, capacity-aware, and shadow-learns per-agent/provider priors before any live
  promotion. `feedback.py completion-events --jsonl` exports the canonical phase envelope used by
  downstream learning; it never fabricates historical observations. Gemini Flash3.8 high/low
  profiles track the adapter rungs, and catalog renames preserve effort when available. The
  retained Pro3.1 pin is still independently checked against the installed catalog.
- **Main-model changes on live work** (`model_change_review.py`, owner decision 2026-12-23; weekly,
  before the switch review): when an agent's main model changes, its first 160 rated implement runs are
  compared with up to 320 from the model it replaced, minus the change other agents saw in the same weeks
  on a model they kept. A clear drop (one-sided p < 0.05) is one `needs-human` issue
  (`instrument_findings`), which closes when the model changes again or a decision is recorded with
  `model_change_review.py cite`. Nothing switches by itself. It replaces the lab task of
  `local-model-profile-trial`, and retires unless each of the next 3 changes gets a verdict and one is
  cited in a model decision by 2027-06-30.
- **Sol/Terra/Luna trial bridge**: `model_profile_trial_bridge.py preflight|prepare|collect-remote|ingest|qualify`
  binds the frozen trial packet to replayable per-profile request IDs, one live shared-capacity
  snapshot, external quarantine artifacts, and strict requested/selected/reported identity while
  preserving provider-resolved identity as null. It never dispatches a remote workflow or writes
  the Brain. The dedicated Workflows runner is pinned and read-only; normal workspace-write Keepalive
  rejects trial profiles and is not a substitute. `collect-remote` binds authenticated GitHub run,
  workflow, source, artifact, archive-digest, and embedded JSON identity before ingest. The 2026-07-10
  serial Terra/Luna/Sol canary passed those checks and was correctly quarantined because subscription
  execution did not expose independent provider-resolved identity. `qualify --manifest ... --envelope
  ... --results ... --quarantine ...` replays the sealed source manifests, request/envelope hashes,
  identity artifacts, and exact quarantine result. Its default output is
  `transport-qualification.json` beside the supplied quarantine; use `--output` for staging. A passing
  qualification releases only the pinned transport and CLI-reported profile contract for future
  no-learning instrumentation. Provider-resolved identity remains null and unclaimed; the canary remains
  ineligible for Brain ingestion, quality-weight updates, and promotion. Provider-attested finalization
  is unchanged. Instrumentation completion events are excluded from Pattern Miner input. Run
  `python3 src/model_profile_trial_bridge.py selftest` before preparing a canary.
- **Pattern-to-capability compiler**: `pattern_miner.py` consumes those seven-phase completion
  envelopes and emits candidate-only capability IR. It is intentionally non-dispatching: inspect
  `~/.codex/orchestrator/pattern-miner-status.json`, `pattern-miner-inventory.json`, and
  `pattern-miner-state.json` after the daily cadence (or run `python3 src/pattern_miner.py status`
  and `inventory`). A useful first check-in is after 7 daily runs or 20 accepted episodes, whichever
  comes first; review candidate evidence, counterexamples, and expiry before promoting anything.
- **Fleet work shapes** (`fleet_shapes.py`, daily): re-keys pattern mining to the population that
  exists. Merged agent PRs are grouped by commit type, label family and the path classes they touched,
  and each shape carries per-agent broke-later, hours to merge, cost and commit count (the rounds
  proxy; the Brain holds no round count). Bot, owner and unattributed rows are excluded. Consumers:
  `capability_advisor`'s `repeated_pattern` precondition, so codemod-campaign is offered where a shape
  recurs across repos rather than on a title keyword, and the periodic report's FLEET-SHAPES lines.
  Artifacts `~/.codex/orchestrator/fleet-shapes.json` and `fleet-shapes.md`; PR facts cached in
  `fleet-shapes-facts.json`; kill switch `ORCH_DISABLE_STEPS=fleet-shapes`.
- **Agent switches** (`agent_switches.py`, daily): the paired observations behind comparative
  advantage. Each keepalive PR's `agent:*` label timeline and commit dates are read once (GraphQL, 25
  PRs per query, cached), every from→to switch lands in the Brain table `agent_switches` with commits
  before and after and the terminal outcome, and the report carries the base rate (measured
  2026-09-17: 7 switches in 986 merged agent PRs over 60 days; `agent:auto` on 14, none of which
  switched). The hashed `sample` step that added `agent:auto` to a share of open PRs was retired on
  2026-09-22: the opener now labels every PR it creates `agent:auto` at creation, so the sample had
  no eligible population and no untreated arm. `auto_label` on each recorded switch still says
  whether `agent:auto` was applied. Since 2026-09-23 the same read also takes the latest keepalive
  state marker from a trusted writer and records each `delegation_log` entry as a `source=policy` row
  carrying its `delegation_source` (`route_weights` / `static` / `unknown`). The delegation policy
  never relabels, so before this every recorded switch was a label swap by some other actor and the
  table could not show whether the route weights were consumed. The report and the tick's SWITCHES
  line print the label count, the policy count, how many of those used `route_weights`, and how many
  PRs' state has been read (an unread PR is never counted as zero).
  Artifacts `~/.codex/orchestrator/agent-switches.json`, facts in `agent-switches-facts.json`; kill
  switch `ORCH_DISABLE_STEPS=agent-switches`.
  Deterministic candidates can then be dry-compiled by `capability_compiler.py`; its reference rail
  proves lifecycle consumption without granting an apply or arbitrary-shell path.
  The scheduled Health 69 artifact consumer was retired on 2026-11-24. Sync-core
  classifies generated sync PRs. The compiler's reference workflow and the
  artifact validator are retained for exercises and historical evidence.
  For a concise check-in, run `python3 src/periodic_report.py --json --window-days 7` and inspect the
  `model_profile_trial`, `model_profile_transport_qualification`, `role_activation`, `pattern_miner`,
  and `dataset` sections alongside the
  generated status/inventory artifacts.
- Candidate extensions are also available through `capability_compiler.py`: skill packages remain
  under a shadow candidate directory until separately promoted, while evidence contracts report
  independent-subject counts, named capture hooks, influence measures, expiry, and rollback.
  Judgment-only candidates can compile into strict, provider/profile-agnostic roles with bounded
  selectors, capacity policy, prompt hashes, expiry, kill switches, and predecessor rollback.
  Generated roles register only in the process-local shadow registry in `roles.py`; they cannot
  alter the static production roster, dispatch work, or mutate baseline behavior. Accepted and
  rejected proposals both join the existing role influence/outcome lineage.
  Repo-specific durable candidates can compile into low-risk managed playbook canaries only after
  exact current path/symbol checks, independent durable evidence, negative examples, dedupe, and
  expiry/rollback validation. `repo_knowledge.py` preserves user-authored `AGENTS.md` content,
  reports managed blocks as `absent`, `stale`, `mismatched`, or `current`, and can merge the hashed
  rule into an optional Workflows capability bundle without replacing unrelated bundle content.
  The writable registry defaults to `$ORCH_LOCAL_RUNTIME/experiments/repo_knowledge.json`
  (`~/.codex/orchestrator/experiments/repo_knowledge.json` without that override).
  `ORCH_REPO_KNOWLEDGE_PATH` still selects an explicit registry. Loading may seed or migrate
  operational state; it never defaults to writing beside code in a verified mirror generation.
  Matches, injections, acceptances, counterfactual rejections, and downstream outcomes reuse the
  existing completion-event and capability-influence planes.

### Telemetry & recovery (ledger_reconcile.py, daily)
- Harvests real cost (agent-reported `total_cost_usd`), latency, tokens, done-markers, **resume
  tokens** (CLI session IDs → `feedback.py resume-hint <run_id>`), and **owner questions** from run
  logs. Backfills killed completions from markers. Classifies a run its provider refused before any
  work as `transient_infra` and records it as a capacity incident, so the seat sheds until the
  provider's stated reset (`provider_limit_deaths` in the summary says why each was or was not).

### Human touchpoints (all non-blocking — see CLAUDE.md attention budget)
- **Owner questions** (interrupt-as-data): agents record a product-level question + the default they
  proceed on; unanswered questions auto-ratify their default at expiry (no possible backlog); answers
  steer future prompts. `feedback.py questions` / `answer <id> "<text>"`, or via the MCP server.
  Since 2026-12-13 a Claude SessionStart hook (`feedback.py questions --session-start`) lists up
  to 4 open questions to a top-level attended session, at most 8 asks a week; `questions defer
  <id>` records a skip, and `questions --funnel` prints the answered share (ARCHITECTURE.md).
- **periodic_report.py / observability_dashboard.py** (weekly) — FYI dashboards, not action queues.

### Interfaces
- **agent_auth_check.py** (CLI-only) — "can every seat actually authenticate and dispatch, right
  now?" Checks the way the FLEET does: it sources each agent's credential file and disables the
  interactive credential store, because a bare `cursor-agent status` in your shell answers about a
  stored session the headless lane never reads (it reports "logged in" with a dead API key and
  "Not logged in" with a live one). Prints the per-seat refresh hint; never prints secret values.
  `--json` for machines; exit 1 only when a seat is *definitively* broken, never on UNKNOWN.
- **mcp_server.py** — exposes the fleet to any MCP client (registered user-scope as `orchestrator`):
  capacity, fleet summary, route weights, capability advice, owner-question list/answer, resume
  hints. Read-only plus three bounded actions — the two owner-question ones and
  `capability_decline`, which records that an OFFERED capability was rejected, why, and of which
  `kind`. No dispatch through this door. A decline is append-only evidence and never a verdict: it
  cannot reach the usefulness posterior, because the capability did not run. Only the kinds that
  indict a binding (`wrong_match`, `scope_too_small`) can propose a demotion — a correct match with
  nowhere to land is recorded and never counted against the capability. `capability_advice` also
  takes `repo_path`, a checkout of the repository under discussion, which lets a capability's
  declared precondition (`applies_to: self | audited_repo | both`, or a named repo fact such as
  "does this repo have an observable surface at all") actually be EVALUATED. A failed precondition
  is explained and never enforced: the offer keeps its place in the list.
- **Cadence resilience** — failing daily/weekly steps back off (`.fail-<step>` stamps,
  `ORCH_CADENCE_RETRY_HOURS`) and ALERT after N consecutive failures instead of retrying hourly.
- **Tick watchdog** — `tick_watchdog.py start` arms at the top of every `--active` tick, before any
  step, as a separate process in its own session. launchd starts no tick while one runs, so a tick
  that never ends silences every cadence: 2026-09-26..10-02, 5d20h, a bash here-document blocked
  writing into its own pipe. Past 90 min for one command or 3 h for the tick (awake time) it ALERTs
  into the tick log with the stuck command and the exact `kill` that frees the tick, and repeats
  hourly while stuck. The next tick's first line reports how the previous one ended and when ANY
  cadence step last recorded an outcome; past 36 h that is an ALERT, which catches ticks that abort
  before reaching a cadence. REPORT-ONLY by the owner's decision: it signals nothing. Live state:
  `python3 src/tick_watchdog.py status`, `$ORCH_STATE_DIR/tick-watchdog.json`, and the `tick` field
  of the `fleet_summary` MCP tool. Thresholds `ORCH_TICK_ALERT_S` / `ORCH_TICK_COMMAND_ALERT_S`;
  kill switch `ORCH_DISABLE_STEPS=tick-watchdog`.
- **Per-step kill switch** — `ORCH_DISABLE_STEPS="feature-scan,redirect-sweep"` (comma or space
  separated) skips named steps. One mechanism instead of a flag per capability. It ANNOUNCES every
  skip (a silent disable is the latched-gate pattern), touches NO stamp (re-enabling makes the step
  immediately due — it defers work, it never fakes completion), and WARNS on an unknown key so a
  typo cannot leave a step running while you believe it is off. Unset/empty disables nothing.
- **Other kill switches** — `ORCH_OFFLOAD_DISABLED=1` refuses at the top of `dispatcher.offload`
  before any spend; `ORCH_REPO_PLAYBOOK=0` stops playbook injection into delegation prompts on the
  next dispatch without editing the registry; `ORCH_TICK_EVIDENCE_DISABLED=1` makes the tick's
  capability consult/verdict step inert from any caller (no consult, no ledger event, no state
  file), which is the module-side twin of `ORCH_DISABLE_STEPS=tick-capability-evidence`;
  `ORCH_CODEX_WORKTREE_GIT_GRANT_DISABLED=1` stops granting a committing codex run its linked
  worktree's git dir (`adapters.codex_worktree_git_roots`), so its argv is exactly what it was
  before the grant, and codex >= 0.158 refuses its `git commit` again;
  `ORCH_AGENT_GH_CONFIG_DISABLED=1` stops pinning a dispatched agent's gh to the config its
  dispatcher's gh reads (`dispatcher.gh_config_dir`), so the prelude is exactly what it was before
  the pin. Inherited explicit config or token authentication remains effective; agents depending
  on the pin return to the empty runtime config and "gh auth login";
  `ORCH_AGENT_GH_GUARD_DISABLED=1` removes the gh write guard from the prelude (the wrapper, `BASH_ENV` and the proxy `ZDOTDIR`), so a dispatched agent's `gh auth logout` or `gh config set` reaches the owner's real gh login and config again;
  `ORCH_CREDENTIAL_REDACTION_DISABLED=1` stops masking credentials in agent output
  (`credential_redaction`), and every place that would have masked says so where the output lands;
  `ORCH_CREDENTIAL_EXPOSURE_SCAN=0` skips switch review's exposure scan, which then reports
  `disabled`, never a zero.
- **Daily compiler cadence** — the active tick atomically publishes completion-event JSONL plus
  pattern-miner status/inventory artifacts. Empty output is a healthy “no eligible history yet”
  result, not a reason to seed synthetic data.

## Governing docs
`ORCHESTRATOR.md` (role/philosophy) · `ARCHITECTURE.md` (data flow) · `FEEDBACK_LOOP.md` (learning
loop) · `EVAL_AND_TESTING.md` (selftest/gate regime) · `PLANNING.md` (roadmap) ·
`improvement_log.py` (the machine-local numbered items + status log; `IMPROVEMENT_BACKLOG.md` in the
tree is a pointer to it) · `CLAUDE.md` (agent rules) ·
**`ADDING_CAPABILITIES.md`** (the enforced procedure for adding or reviving a capability, and the
nine failure modes it exists to stop).
Durable audit history: `Code/Audits/Orchestrator/`.
Remote CI: `docs/CI_LINT_BASELINE.md` (what the Gate checks, what is deferred, and what would clear each deferral).

## Adding a capability (enforced)

`capability_admission.py` is the admission gate, and unlike the other capability tooling it is
PROSPECTIVE: everything else checks the capabilities that already exist. A capability must arrive
with ten parts — a recorded dedup finding, a caller, a heartbeat on the executed path, a
recurrence fixture, an outcome path (declared consumer **and** learning sink), a kill switch, a
rollback, an expiry-or-cadence, **a surface that can offer it**, and **a consumer shown to act**
(`file.py:symbol` that resolves, and `acted_on > 0` within 14 days for a selected capability). `--preflight '<spec json>'`
answers six of them before the code is written, returning caller/heartbeat/fixture as explicit
obligations rather than skipping them.

The ninth (`findable`, 2026-08-23) exists because the first eight make a capability invocable and
observable and none of them makes it findable: 22 of 43 capabilities were bound to no surface at all,
so nothing could offer them and no amount of running could produce evidence for them. It distinguishes
`bound_nowhere` from `bound_to_unconsulted_surface` — `capability_advisor.CONSULT_SITES` declares
which surfaces a caller actually names — because the fixes differ, and it states what it does not
check (a surface invoking the entrypoint with no surface attribution needs that surface's own prompt,
which is outside this repo).

It also tracks **commitments**: a citation to a dated record that does not exist, or a deadline that
passed with no record naming its subject, fails `test_capability_admission.py`. That check exists
because a scheduled trial review fired on time, wrote nothing, and let a flag revert by timeout for
36 days while live code cited the record nobody wrote.

Enforcement binds on capabilities registered from 2026-08-21, and each requirement carries its own
date (findability from 2026-08-23); the pre-cutoff set is reported as drainable debt on every run,
with its causes and its drainable count, and does not fail the suite. Rationale and the failure modes:
`ADDING_CAPABILITIES.md`.

**Evaluating a capability's potential is a separate question from admitting it, with its own rule**
(`CLAUDE.md` §6, owner rule 2026-10-04): a capability's record under the conditions it happened to
run is evidence about its wiring, not its concept. Demand is measured from the population of
situations it exists for, independently of invocations; the mechanism is traced to its first
weakness, downstream included; the smallest full test in a real situation is designed before any
verdict; "hand use" and an untraced "hold" are not verdicts; and the first question before
concluding "no potential" is whether the evaluation itself was deficient. `ADDING_CAPABILITIES.md`
Part 3 keeps the register of assessment failures that have recurred (A1–A7).

## Capability activation inventory

`python3 src/capabilities.py usage` answers the question the inventory cannot: **why** a capability is
not being used, and what would change that. It reports invocations/week, `evidence_debt` (how many
further independent durable reuses the promotion policy still wants), and one next action per
capability, rolled up into READY TO LIFT / PROMOTABLE / MEASUREMENT GAPS / WORTH FEEDING / RETIRE
CANDIDATES. The distinction that matters: a gate is usually **starved of evidence**, not awaiting a
decision — `_causal_readiness` needs ≥3 independent durable reuses, so a capability nothing invokes
can never lift no matter how often it is reviewed. `unblock()["feed"]` marks the only class worth
spending real capacity on; measurement gaps and retirement candidates are explicitly NOT fed.

`gate_readiness()` evaluates a capability's OWN `evidence_threshold` for any status (the causal
reconciler consults readiness only for `canary`). Encode countable bounds in the optional
`gate_criteria` field; name anything the causal record cannot supply under `requires`. **A gate is
never reported ready while any criterion is unevaluated** — un-encoded prose, missing observations,
and unrecognised criteria all block readiness, so silence cannot read as a pass. Layer 2 reports
readiness; lifting a gate stays a deliberate act (see the safety-switch policy in CLAUDE.md).

**An expiry ends by decision, not by timeout.** Every row carrying an `expiry` is retired when it
passes (`KNOWN_GATES` rows get `GATED_TTL_DAYS` at registration), and that retirement is the safe
default. Holding a row is the other decision, and it must be written down:
`python3 src/capabilities.py renew --name <id> --reason "..." --evidence-ref <ref>` extends the expiry
to a fresh `GATED_TTL_DAYS` from today and appends a `renewed` event with the reason, the evidence
and the row's own activity. It refuses without both, never stacks, and never undoes a deliberate
retirement, but a row its EXPIRY retired comes back to the status the timeout interrupted. Nothing
renews on a schedule. `switch_review.py`'s weekly sweep only names the rows within two review
windows of their expiry, or retired by it that recently, with the command (`gate_expiry`, FYI only).

**Invocation refuses at the effective deadline, read-only.** Routing and compiled invocation do
not wait for that sweep: `capabilities.capability_expired` (the same `now >= expiry` boundary the
timeout uses, applied without mutating the row) makes `capability_routing_decision` reject an
expired row as `expired` with the baseline fallback, and `capability_lifecycle.invoke_compiled_target`
refuses before any producer runs. Prompt injection (`repo_knowledge.append_context`) and fresh managed AGENTS.md exports (`export_agents_md`) honour the same `expires_at` boundary for managed playbook rules, so an expired rule stops steering dispatched agents and newly generated exports at once; already-published AGENTS.md exports change only on the next `update_agents_md` run. The effective deadline for a compiled target is the stricter of
the ledger `expiry` and the artifact `expires_at` on its binding. The same entrypoint also refuses
when the ledger row's declared `kill_switch` env var carries its declared value (`kill_switch`),
when the ledger marks `rollback_pending`, or while the target's `rollback.phase` is `pending`
(both `rollback_pending`); `capability_targets.invoke_target` applies the same expiry, kill-switch
and pending-rollback refusals to direct callers. A ledger that cannot be read at all fails
closed as `ledger_unreadable` on both entrypoints rather than raising or masquerading as
`expired` (renewal cannot repair a corrupt ledger). A refusal returns `invoked: False` with that
reason, writes no registry/binding invocation and records no consumption edge.

Do not maintain a second static list of supposedly active or gated features here. Generate the
current inventory with `python3 src/capabilities.py inventory` (or inspect
`~/.codex/orchestrator/capability-inventory.md` after an active tick). It distinguishes deliberate
gates, canaries, no matching work, matched-but-not-invoked seams, missing outcomes, and stale active
capabilities from ordinary code maturity.

### Authoring a batch of issue bodies

PromptAgent was retired on 2026-11-28 (see `ARCHITECTURE.md`); the batch CLI below still runs by
hand. It accepts `dispatch_prompt` (the default worker contract) or `issue_body`
(AGENT_ISSUE_FORMAT sections, without a task type). A batch JSON is a list of objects
with `target` and `goal`, plus optional `target_detail`, `context`, `repo`,
`acceptance_criteria`, `constraints` and `expected_paths`. Run:

```sh
python3 src/roles.py prompt --batch items.json --output issue_body --dispatch --output-dir bodies
```

One routing decision selects the backend for the batch. Each item receives its own
validated output and role-run ID, grouped by `batch_id`; the manifest records rejected
items too, but no rejected body is exported. Without `--dispatch` or item replay proposals,
the command writes and prints a manifest without generated prompts or authored bodies.
`--proposal-json` remains
available for single-item replay; a batch item may carry its own `proposal_json`.
The tool authors local files only; filing issues remains the caller's responsibility
under the target repository's issue-format gate.

Choose a fresh `--output-dir` for each batch; existing directories are refused to preserve prior bodies.

The weekly switch-review report also consumes firing-monitor regressions and overdue rows. It pairs
the current ledger heartbeat with the declared cadence step's success-stamp age and artifact time,
so missing heartbeat instrumentation can be distinguished from stopped steps. Missing evidence
remains UNKNOWN, and this section raises no additional owner questions or automated actions.

Credentials an agent prints are masked before this tool writes or returns them
(`credential_redaction`): `dispatcher.offload` masks stdout, stderr and the agy log; the completion
step masks a detached run's own log segment in place; the experiment and UX-review panels mask
their output before it reaches the Brain. The agent CLIs' own transcripts are outside its reach.
The weekly switch-review report carries a `credential_exposure` section, FYI only: the files under
the dispatch-log and agent-runtime directories that hold the gh token's exact value or a
GitHub-minted token, the newest first. It deletes and edits nothing; a secret file it cannot read
is reported UNMEASURED, never as zero. `python3 src/credential_redaction.py scan --root NAME=PATH`
runs the same report by hand.

### Retrospective adjudicator shadow evidence

`python3 src/adjudicator_retro.py --limit 5` collects real merge-bound verifier packets without
calling a model. Add `--dispatch` to run the existing router-selected adjudicator in shadow;
repeat the bounded command to resume, or add `--retry` for failed evidence/dispatch attempts.
Only role-run evidence and the state report are written; delivery outcomes, labels and merges
stay under the existing delivery rails. Weekly switch review reports graded agreement against
later durability, the merged-PASS baseline, and measured versus unknown cost. At the closer
consult seam supply `context.verifier_verdict` and `context.merge_disposition`; the adjudicator
is offered only when those recorded values disagree.


To prepare the complete collected bytes as input to the existing adjudicator role:

```sh
python3 src/adjudicator_retro.py --prepare-collected-case CASE_ID --report saved.json \
  --repository /local/checkout --output new-case.json
```

This recollects the explicit source and `git-path:` acceptance inventories at the evaluated
revision. Missing files, empty inventories, invalid packets or a packet exceeding the total
UTF-8 byte budget fail before output; evidence is never silently truncated. Output must be new.
`--packet-byte-limit` defaults to 1 MiB and bounds both the saved UTF-8 JSON and the role's
ASCII-escaped case rendering, independently of the per-file `--byte-limit`.
The resulting case is accepted by `roles.py adjudicate --case-json new-case.json`; preparation
itself does not call that role, write the Brain, or change the saved report. Collection covers
only the supplied inventory. The existing retrospective metadata-only floor remains in force,
so complete byte transport does not admit semantic acceptance, change historical NON_PASS,
or establish measured cost/later truth. Explicit role dispatch remains a separate operator action.

To qualify complete contents for shadow semantic judgment through the existing role:

```sh
python3 src/adjudicator_retro.py --judge-collected-case CASE_ID --report saved.json \
  --repository /local/checkout --qualification qualification.json --output new-judgment.json
```

The qualification file names `comparison_base` (the evaluated commit's first parent),
`snapshot` (`number`, `headRefOid`, complete `body`), and ordered `criterion_mapping` entries.
Each entry preserves one full acceptance criterion and supplies `evidence_locations` drawn
from the collected acceptance inventory, `unknowns`, or both. Each UNKNOWN names
`evidence_ref`, `owner` and `next_action`. The saved row's `inventory_provenance` must contain
the complete `source_criterion_tasks` body and matching `pr_body_sha256`. The entire local
Git diff, saved PR inventory and declared source inventory must match; only additions and
modifications of regular UTF-8 files are supported. Modified files include both revisions.

This is a dry run unless `--dispatch` is explicit. The full prompt, including escaped Unicode
and caller context, must fit `--packet-byte-limit` (default 1 MiB); increase that explicit
budget only when the selected backend can accept the complete evidence. Nothing is truncated.
Output must be new and the saved report remains unchanged. Qualification permits semantic
judgment only: snapshot authenticity, external inventory exhaustiveness, native execution/cost
and later truth remain separate UNKNOWNs. JSON input to `roles.py` and persisted retrospective
report results retain their evidence floor, even if their fields claim qualification.

### Route export publication safety

Publishing requires a positive local route-weight evidence version. Missing databases,
empty databases and databases without route weights remain usable for local shadow
inspection but cannot publish. All-false task evidence is also an absolute refusal.
Capacity-only changes with identical task evidence publish immediately. Partial
per-task regressions use the single 24-hour hold described above; do not recover
routing by restoring an old whole document containing stale capacity. The daily
mirror cadence and one-off publishers use the same publication guard.
