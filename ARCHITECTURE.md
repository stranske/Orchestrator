# Orchestrator architecture — rails vs. agent-roles

> **Keeping this current (CONTRACT).** This file and [`orchestrator-loop.svg`](orchestrator-loop.svg)
> are the source of truth for the rails/roles taxonomy and the loop. **Any change to the system's
> stages, components, the rail/role classification, the feedback surfaces, or the role registry
> (`roles.py`) MUST update BOTH this doc and the diagram in the same change.** `PLANNING.md` and
> `ORCHESTRATOR.md` point here — do not let them drift. If you touch `roles.py` / `route_role` / the
> registry, or move a component across the rail/role line, updating the diagram is not optional.

![Orchestrator loop: deterministic rails vs. callable agent-roles](orchestrator-loop.svg)

## Status-driven local closer

`closer_dispatcher.py` composes existing rails for the local closer lifecycle;
`closer_queue.py` persists guarded target actions. The staged production path adds
`closer_evidence.py` incremental preparation and `closer_pipeline.py` durable
completion-driven pools: fresh evidence preparation runs independently of CI
status, router-selected low-effort workers classify current findings, and only
explicit ambiguity or substantive/security/conflicting evidence enters the
existing closer exception path. Per-target act callbacks immediately re-enter the
existing queue with separate durable action ledgers. The pipeline is a deterministic
coordinator, not a new agent role or demand scheduler. Claims serialize mutations;
`acceptance_ok`, exact-head `merge_guard`, native `verifier_evidence`, verifier
deduplication and the existing source-closure actor retain authority. Cheap output
is advisory and cannot become a trusted disposition. A separate pipeline receipt
preserves any legacy queue state during migration.

`collect_native_evidence` exposes the same capped artifact-download and complete
review-pagination bindings used by PREPARE. Standalone collection therefore uses
the production transport contract rather than treating omitted callbacks as
missing task evidence. The sealed Runtime includes string-invoked merge and
frontend-verification entrypoints plus their import dependencies; unavailable
external browser helpers still refuse their checks.

The exact registered finite scoped production callbacks use observation-purpose
scope validation at target admission, PREPARE and INTERPRET. Historical possible
effect overlap is retained as evidence rather than a pre-reasoning refusal;
snapshot integrity/freshness, complete aliases, global corruption, live resource
locks, ownership, pools and unresolved current-shard barriers still refuse unsafe
admission. ACT, exception repair and reconciliation retain effect-purpose
historical conflict checks. Generic and legacy callbacks do not receive this
observation policy; no old UNKNOWN is cleared or replayed.

Finite INTERPRET uses explicit `data_only=True`: a qualified Claude binary
disables tools and customizations, receives self-contained validated packet content
through the owned stdin transport, and retains normal profile, process and result
evidence. Unsupported binaries/providers refuse this opt-in before provisioning;
normal offloads are unchanged. Missing or contradictory evidence is assessment
context, with explicit context omissions rather than a false inspection claim.
Invalid or cross-target packets still refuse model admission. Deterministic
wait/complete/verification decisions retain their existing native routes, and no
model output grants acceptance or effect authority. Legacy readiness is unchanged.

Before low or exception workers run, a deterministic evidence-readiness rail
checks the retained packet, delivery identity, original sources and the raw inputs
for the requested action. Known collection gaps become typed pending dependencies
with their exact missing inputs and retry triggers. Missing and ambiguous delivery
links remain distinct. A bounded resolver may identify a unique merged delivery
head only by proving that it contains every other linked delivery merge; all
candidates and exact ancestry evidence remain bound to the original source.
The producer publishes an explicit ready or collection-failure result after
assembling action-specific raw inputs. Packet integrity alone does not admit model work. Substantive current review and
bound NON_PASS triage may use partial optional evidence; readiness grants no
acceptance or action authority. Stable source transformations require typed senior
resolution preserving original criteria. Redacted review bodies require complete
pagination, no truncation and verified retained displayed bytes.

The finite closer extends this same rail with action-specific necessity levels
and `evaluation_ready`: enough input to evaluate, not pre-certified acceptance.
Missing necessary inputs invoke a gap-directed collection task on the existing
low route; selected native sections refresh, raw progress is retained, and the
same screen returns recovered work to ordinary closer judgment. Optional extras
cannot block. A durable read journal suppresses unchanged no-progress collection
and resumes saved plans after authoritative capacity resets. Confirmed collector
root causes are batched through existing duplicate/search/filing primitives after
processing; upstream reporting never gates a recovered PR. See
[`docs/CLOSER_EVIDENCE_RECOVERY.md`](docs/CLOSER_EVIDENCE_RECOVERY.md). This adds no
parallel evaluator, aggregate runtime cutoff, action authority or historical
queue migration.

Postrun validates assignment accounting and actual remaining budget before end-round
or relay. No pass quota or one-complex-repository limit can authorize early stop.
Unknown mutation outcomes reconcile before retry, source/review/head changes
invalidate prior evidence, and verifier requests are deduplicated. Source closure
composes the separately owned supervisor actor when deployed and explicitly enabled;
this coordinator does not enable it. Deployment uses the existing mirror sync and
canonical local prompt renderers, preserving demand scheduling and safety gates.
The same resource rail offers explicit terminal-owner reconciliation for historical
unbound advertisements and Core intents. It probes the recorded process and
process group, holds original ledger/resource locks, re-reads remote target state
and all-head native writer evidence, and compares exact intent/observation bytes
before a durable audit and atomic retirement. Diagnostics expose eligible plans
and per-reason counts; they never apply them. The original operation/pipeline
UNKNOWN, admission deadline, acceptance and effect-retry barriers remain intact.
New legacy advertisements require a pipeline or native-operation causal binding.
No new coordinator, role, activation flag or live-state migration is introduced.

The resource rail records causal run/revision/identity/work-key bindings before
staged-pipeline legacy actions. Exact-plan reconciliation independently validates a completed
no-operation evidence wait under the original locks and archives its evidence
before retiring only matching advertisements. Historical records without causal
binding and all uncertain operations remain held; no acceptance or global-stop
authority is added. Interrupted action boundaries preserve original audit rows
and project only to reconciliation; unsupported continuation facts and unresolved
reservations retain the global invalid-stop verdict. Opt-in scoped continuation
uses the existing target leases and alias locks with a read-only hash-bound
quarantine census. Anchored incomplete items fence their repository and known
PR/source/branch/configured-worktree aliases before model or effect callbacks;
unbounded shared corruption remains an explicit global hold. Disjoint shards
receive separate bounded windows while existing shard and legacy deadlines remain
unchanged. Immutable pre-callback refusal evidence grants no acceptance or
historical retirement authority. Named scoped completion and global historical
stop validity remain separate facts.

**Runtime ownership and the campaign layer (`src/closer_campaign.py`, 2026-10-19).** The Orchestrator
owns the closer *runtime*: capacity routing, parallel bounded workers, handoffs, recovery, release
management and desktop adapters, and it distributes that runtime by pinned manifest. Workflows owns
the portable closer *core* (process, evidence, action safeguards, basic runner); the Orchestrator
loads a closed hash-bound Workflows package through `CoreBundle`. Remote actions use
`GitHubContentsOperationStore`/`NativeGitHubTransport` through `submit_effect`; a local Core
store supports offline preparation only. No private alternate action lock exists. Names are descriptive;
no repository is renamed. A runtime manifest binds module digests, runtime, command, candidate and
state versions, and declares the Core contract (`closer-operation/v1`). Rails: durable campaign
record -> `reconcile` -> `next_action` -> bounded `worker` (existing dispatcher, existing `claims`)
-> durable result; the scheduled controller tick (`controller_entry`, loaded from the pinned path and
digests by `scripts/install_closer_campaign_hook.py`) resumes every `*.campaign.json` after worker
death or capacity failure. Uncertain dispatched writes reconcile and are never retried. See
[the campaign contract](docs/CLOSER_CAMPAIGN.md).

The optional pinned dispatcher binding propagates into each child action backend. Native
freshness, Tasks/AC, exact-head merge guard and verifier rules still run inside the Core
intent fence. Core currently supports merge and verify; review responses and source
closure hold for unsupported capabilities. Old deployed invocations retain their native
behavior until migration. Worker pauses precede scheduler, delegate and effect entrypoints;
controller ACTIVE cannot override a paused or unknown worker. Desktop qualification needs
a registered observer reading native app/run events plus hash-bound phase artifacts.
Launcher/harness receipts remain insufficient. The native round wrapper reserves its
original deadline for one A/B/C, but the installed postrun's unconditional cleanup lacks
a token-safe adapter: new apply rounds remain held rather than risking successor cleanup.
Source/schema pins and relocatable package checks prove packaging, not desktop acceptance.


See [the operating contract](docs/CLOSER_DISPATCHER.md) for trusted disposition input,
resource bounds, recovery and separate operational acceptance.

### Retired closer entry-point caller inventory (2026-11-21)

The legacy `src/closer_*.py` modules were retired in `0ff92fe3` (#1114) and `bc077c6f`, leaving
`closer-core` outside this tree and `src/closer_csv_completion.py` as the only remaining
`src/closer_*.py` module (active `feature_goals.py` completion reader). Historical prose above
and under `docs/CLOSER_*.md` is preserved unchanged; the tracked script dispositions after
inventorying all repository callers (`src/`, `scripts/`, `tests/`, `.github/`, `config/`) are:

| Entry point | Callers in repo | Dependency status after `src/closer_*.py` removal | Disposition |
|---|---|---|---|
| `scripts/install_closer_dispatcher.py` | `tests/test_install_closer_dispatcher.py` (sharded), operator dry-run/apply CLI | Reads `docs/closer-dispatcher-policy.md`; `--apply` requires host mirror `closer_dispatcher.py` (retired from `src/`) | **Retained & repaired:** reaches `--help` and default dry-run with zero writes; `--apply` validates every prerequisite (sources, renderers, opener TOML, mirror `closer_dispatcher.py`) and fails cleanly **before** creating `.install-closer-dispatcher.lock` or any backup. |
| `scripts/install_closer_campaign_hook.py` | `tests/test_closer_campaign_hook_loader.py` (sharded), `ARCHITECTURE.md` | Deferred `check_manifest()` imports removed `closer_campaign` | **Retained & repaired:** reaches `--help` and `--dry-run` with zero writes; non-dry-run CLI catches missing retired `closer_campaign` and exits cleanly **before** writing `--out` while preserving compatibility when a validator module is supplied. |
| `scripts/stage_reviewed_repo_publisher_exclusion.py`, `scripts/apply_reviewed_repo_publisher_exclusion_stage.py` | `tests/test_reviewed_repo_publisher_exclusion_stage.py` (sharded) | Self-contained stdlib; no `src/closer_*.py` dependency | **Active delivery continuity — retained unchanged.** |
| `scripts/closer_host_restore.py` | None (historical doc/fixtures only) | Imported deleted `src/closer_host_restore_contract.py` (`bc077c6f`) | **Retired & removed** (caller-free). |
| `scripts/closer_publisher_package.py` | None (historical doc only) | Imported deleted `src/closer_publisher_closure.py` (`bc077c6f`) | **Retired & removed** (caller-free). |
| `scripts/measure_closer_acceptance.py` | None (historical `artifacts/category46/` only) | Imported deleted `src/closer_stage_feedback.py` (`bc077c6f`) | **Retired & removed** (caller-free). |
| `scripts/render_closer_admission_hook.py` | None (historical `docs/closer-delivery-continuity.md` only; active publisher exclusion does not call it) | Companion renderer for deleted `src/closer_admission_continuity.py` (`0ff92fe3`) | **Retired & removed** (caller-free). |
| `scripts/render_closer_native_entry.py` | None (historical doc only) | Imported deleted `src/closer_native_observer.py` (`bc077c6f`) | **Retired & removed** (caller-free). |
| `scripts/render_closer_native_hooks.py` | None (historical docs only) | Required deleted `src/closer_native_lease.py` and `closer_dispatcher.py` (`bc077c6f`) | **Retired & removed** (caller-free). |

No stage, component, rail/role classification, or feedback surface moved; `orchestrator-loop.svg` is unchanged.

## Where this sits in the larger pipeline (READ FIRST)

**This document describes ONE COMPONENT.** Everything below — rails, roles, the feedback loop — is
internal to the Orchestrator. The pipeline it participates in has its **system-of-record in the
`Workflows` repo**, and nothing in this file can tell you what that pipeline is doing. Reading only
this document has already produced confidently wrong fleet-level conclusions.

```
  issue producers: repo-review uploader (Workflows), closer-core follow-ups, health jobs, sessions
                                                                    |
                                                     opener-core (local, outside this tree)
                                                     judges + starts existing issues, own PR cap;
                                                     opens the bootstrap PR in invite-mode repos
                                                                    |
                                        KEEPALIVE (Workflows GitHub Actions) drives each PR:
                                        agent:* label + green Gate + unchecked tasks -> rounds,
                                        stands down when all acceptance criteria are checked
                                        -- OR, for a LOCAL start (router.choose_mode, local
                                        first), local_loop.py drives it: agents:local-loop,
                                        CI-feedback rounds on this machine (see below)
                                                                    |
                                                     closer-core (local) merge -> verify -> close,
                                                     or follow-up issue, or park
  session PRs (Claude Code, cloud or local; no issue) -> closer-core orphan path: judged, then
                                                     merge_guard (cloud after 30 quiet min, local after 7 d)
  closer-core takes merge-loop's per-repo merge turn (~/.codex/bin/merge-loop.py) around each merge_guard
  call when it is free; a held turn defers that merge at most 2 rounds, then it merges without the turn.
  sync-core (local) classifies generated sync PRs and hands findings to their owners;
  Maint 71 (Workflows Actions) is the only merger of sync PRs.
  coverage autopilot (local launchd timer, ~/.codex/bin/coverage-autopilot.py) opens a coverage
  round issue for a repo below target and starts a testgen agent on it via dispatcher.delegate.
```

**The coverage autopilot is `coverage-testgen-trigger`'s delivery (owner decision 2026-12-06).** The
in-tree `src/coverage_testgen_trigger.py` (a weekly dry run behind `ORCH_COVERAGE_TESTGEN`, which
stays off) was wired for this repo only and nothing read its output; the row now names the
autopilot as entrypoint and caller. `value_chain_monitor` reads its log and state (repos read below
target, rounds opened, rounds dispatched) and the Brain's `testgen` runs on those rounds for acted
on, outcome and durable success; the daily capability outcome bridge credits its completed passes
as `invocation` heartbeats. No stage, component, rail/role classification or feedback surface
moved; `orchestrator-loop.svg` is unchanged.

**`testgen-lane` is graded on its gate's saved result (owner decision 2026-12-23).** `dispatcher.plan_dispatch`
puts the exact `testgen_gate.py` command in every local test-writing brief (the lanes send their own brief, so
the template that names it never arrived). The gate saves each verdict in the worktree's own git dir;
`ledger_reconcile complete` stores it in the Brain (`testgen_gate_runs`), and
`value_chain_monitor._testgen_population` grades the lane on it from the first recorded run. The gate turns a
repo's own pytest-cov settings off while it measures. No stage, role or feedback surface moved;
`orchestrator-loop.svg` is unchanged.

The whole lane design (controller seats, opener-core, closer-core, sync-core, the local loop, holds, and the
model families) is described for the owner in `Audits/closer-lane-2026-11/design/lane-design.html` (and `.pdf`)
in the owner's workspace, updated 2026-12-11. Change it with this diagram when a lane's design changes.

**Hosted seat (owner decision 2026-11-24).** The system must run locally or hosted, independently, with the same
work patterns. So the same lane code also runs as a fourth controller seat on GitHub Actions
(`.github/workflows/lane-seat.yml`).
- **Where the code comes from:** the private snapshot repo `stranske/lanes`, which the local seat republishes after every pass. The local lane repos stay the source.
- **When it runs:** only when the last pass by any seat is older than 45 minutes (`stamp.json` on that repo's `state` branch).
- **State:** the lanes' decision ledgers travel on the same branch, so a hosted pass decides from the same state as a local pass. A cold ledger was shown to change decisions. The Mac also writes a read-only copy of its capability ledger (`lane-capabilities/capabilities.json`, the live ledger without each row's `event_history`); the hosted seat pulls it and points `ORCH_CAPABILITIES_PATH` at it, so closer-core can resolve capability versions and record its Brain outcomes. Files the Mac owns (this copy, `capacity.json`, the handoff sentinel) are pulled by the hosted seat and never pushed back.
- **Imports:** the seat imports this repo's `src` as `ORCH_MIRROR`.
- **Brain writes:** a runner's Brain is thrown away, so the seat sets `ORCH_FEEDBACK_JOURNAL` and `feedback.py` journals every top-level call of its public writers (`@_journaled`: `record_run`, `record_outcome`, `record_role_run` and the rest). The file travels on the `state` branch; before every local pass the Mac replays it into its own Brain with `feedback.py journal-replay` (the same writers, so a replay merges). The file is deleted only after its replay ran; lines the replay rejected are kept in `feedback-journal/rejected.jsonl` and counted in the pass's line, and a replay that cannot run deletes nothing and prints `waiting N file(s), drainable 0`, so a hosted write that has not reached the Mac stays visible. The seat prints `journal-coverage` each pass: the journal replayed into an empty store and compared with the runner's Brain table by table, so a table whose row count differs (a write made outside those writers) is named instead of lost; it compares row counts, so a raw update that changes a row's content without adding one is not detected. A replay runs each call under a clock frozen at its journaled time, so defaults taken from the clock and clock-derived identities come out as on the runner; applied lines are recorded in `journal_applied`, so a retried replay skips them; completion payloads are journaled with sensitive fields and secret-shaped values already redacted; a write made inside a caller's open transaction (`conn=`) is not journaled; coverage names its table only when that write changed the table's row count. Without the journal, a hosted start's `remote:` row, which `keepalive_outcomes` joins keepalive results to, never reached the Mac.
- **Lanes:** scheduled passes run closer, sync and opener, in that order. All seats use the existing shared lease and freshness check. The [hosted opener trial](https://github.com/stranske/Orchestrator/actions/runs/45946442649) started the worker for Manager-Mosaic #172 during Mac downtime. Single-lane manual dispatch remains available.

**The Orchestrator's four real interfaces to that pipeline:**

| Interface | Direction | What it is |
|---|---|---|
| `capacity.py` | pipeline → here | The lanes read it to choose which agent gets an advisory review |
| `orchestrator_review` fallback | pipeline → here | A review-fallback path routes an advisory review through this tool |
| `capability_propensity --deliverable` → `capability_outcome_bridge` | pipeline → here | Lane verdicts name a PR explicitly; the bridge joins positive versioned verdicts to keepalive runs and records capability influence edges |
| `tick.py --active` → `delegate_remote` | here → pipeline | Applies `agent:*` labels, driving keepalive on REMOTE capacity — **shadow by default since 2026-09-03** (`ORCH_DISPATCH_LANE=1` re-enables): 14 dispatches in 30 days, none shown to be the labelled agent's work — the 5 credited merges were other lanes' work or empty (a local run's PR merged before the label, an empty bootstrap, a bootstrap the closer finished, 2 codex PRs the labelled agent never ran on), the 2 PRs closed unmerged were bootstraps whose agent round never completed, and 7 labelled issues closed with no PR from the labelled agent, 4 of them delivered by codex keepalive or by hand (re-measured 2026-10-04 from keepalive's runner records) — while keepalive ran 1,239 rounds without it |

| `router.choose_mode` + `local_loop.py tick` | both | **Local first (owner decision 2026-11-08).** opener-core asks the router WHERE a start runs; a local start's PR carries `agents:local-loop` (never `agents:keepalive`) and the controller pass runs `local_loop.py tick`, which gives it hosted keepalive's CI-feedback rounds locally. Section "Local keepalive loop" below. |

So this tool is a **capacity advisor, a review router, and (in shadow unless deliberately enabled) a keepalive driver**. It is **not** the
fleet's work-discovery engine: `backlog._is_ready()` is this tool's own private discovery path, and
the fleet's work originates from the approved-issue queue, not from `status: ready` labels.

### Two things that will mislead you if unstated

**The word "orchestrator" is overloaded.** The keepalive contract in `Workflows` has a section headed
*"Orchestrator Invariants"* which means the **GitHub Actions concurrency and round orchestration** —
a different system from this repository. When a Workflows doc says "the orchestrator", assume it means
the Actions workflow until proven otherwise.

**Double-dispatch is prevented by a coarse heartbeat, not a per-target lock.** `orchestrate.sh
--active` writes a freshness heartbeat; the lanes' prerun reads it and yields that round. Fail-open —
absent, stale or malformed means the lanes proceed normally. One side drives at a time, but the
exclusion covers a whole ROUND (~15-minute freshness), not an individual issue. `claims.py` is local
and does **not** span the lanes' GitHub execution, so do not add a dispatch path that assumes
per-issue locking.

**Metrics from this tree are scoped to this tree.** `backlog.json` counts, `issue_readiness` verdicts
and `true_open` describe this tool's own dispatch lane, never fleet throughput.

## Local keepalive loop + local-first mode choice (built 2026-11-08)

Owner decision 2026-11-08: mirror the hosted keepalive loop for local agents, route LOCAL FIRST, and
offload to GitHub when local load would hurt performance. Two rails, no role:

- **`router.choose_mode(task_type, cap, tried=, needs_local=)`** — the mode is the router's output, like
  the agent. Local while `router.local_capacity()` is ok: fewer than `LOCAL_AGENT_CAP` (3) live local
  delegate claims AND 1-minute load < 2 x cores. Offload to hosted keepalive (`select_remote_agent`)
  when local is full, loaded, or no untried agent can run locally; work that needs local (a
  workflow-file edit a hosted token cannot push) waits for a slot instead. The cap is measured: merge
  rate of 905 local delegations (14 days) by OTHER local agents running at start was 71% (0), 74% (1),
  68% (2), 57% (3), 65% (4+). The answer carries a reason, and `dispatcher.delegate(rationale=)` /
  `delegate_remote(rationale=)` record it on the run row, so durability compares by mode and by why.
  `local_capacity` prints blocking and drainable together (`local agents 3/3 (drainable 3)`); the claims
  it counts are the claims that drain it (released by each agent's wrapper on exit).
  A host with no local agents says so with `ORCH_LOCAL_AGENT_CAP=0` (`router.local_agent_cap`; the hosted
  GitHub seat, `lane-seat.yml`, owner decision 2026-11-24): every start offloads to hosted keepalive,
  local-only work waits for a seat that has local agents, and closer-core gives its repairs to hosted
  keepalive too (owner decision 2026-12-23), deferring only a workflow-file repair. That
  line prints `local agents 0/0, drainable 0 here` and names the setting, because nothing on that host drains
  it. Unset or unparseable keeps the measured cap of 3. Without it a runner's absent claims file read as
  unknown and failed toward LOCAL mode.
- **`local_loop.py tick`** (controller pass, ~15 min) — one GraphQL search per tick for open PRs labelled
  `agents:local-loop`; a PR whose head and check rollup were already acted on costs nothing more. When CI
  reports on the head the last round pushed: red -> re-run the agent on the PR's head branch (lane
  `closer` worktree via `dispatcher.delegate`) with the failing checks and their error lines (job logs,
  REST, max 3, never while the shared REST reset is in the future); green -> the issue's acceptance
  commands on that exact head (`keepalive_supervisor._closure_gate`), then another round while boxes are
  unchecked or acceptance fails. Every prompt injects Scope/Tasks/Acceptance from the source issue and
  `Progress: k/n`. Boxes in the source issue are ticked from evidence: the agent's `LOOP-TASKS-DONE:`
  claim against a green head, acceptance boxes on an acceptance PASS. A round is productive if it pushed,
  ticked or turned red -> green; 2 unproductive rounds rotate to an untried agent. A recorded provider
  refusal or a nonzero exit within 120 seconds, classified from its done marker after a 120-second
  ledger grace period, closes the round without changing the stall count or using the round cap.
  A tick that sees a short failed exit during the grace period leaves the round open until a later
  tick sees the incident or the aged marker.
  Every exit is motion:
  **done** (green + acceptance PASS or none named + all boxes) leaves the merge to closer-core; **hand-off**
  to hosted keepalive (label swap, recorded as a mode=remote start with its reason) at the 12-round cap,
  with no untried agent, after 2 h without a local slot, after 1 h with no check on the head, or after 3
  failed round starts. One owner per PR: the loop strips a stray `agents:keepalive`/`autofix`;
  `ensure-keepalive-labels.sh` skips `agents:local-loop`; closer-core waits on a PR the loop owns while
  `local_loop.owns()` is true (active and ticked within 2 h), so a stopped loop never latches the PR.
  `local_loop.py status` prints pass number (a): looped PRs merged with >= 2 CI-feedback rounds.
  Each status row also says what became of the PR (merged, closed unmerged, open), and the loop is a
  value-chain monitor row (`local-loop`), so it stays watched after the pass queries' stop rules.

## The one rule: selection stays deterministic; judgment becomes agent-roles

The discriminator for "should this be an agent?" is **who decides the next step — code or the model.**

- **Do NOT agentify the Decide stage's selection step.** Choosing *which agent/LLM* does a piece of
  work (`router.select_agent`) looks like judgment, but it is a **learned policy**, not an LLM call —
  and it is the signal `feedback.py` estimates. Replacing it with an LLM would (a) blur the
  credit-assignment the learner depends on, (b) add per-item token cost, and (c) make routing
  non-reproducible and un-A/B-able. Selection is the place that **stays code**. The agentic layer may
  *override* the router (the seat already does), but the router itself is a rail.
- **Agentify judgment under an open/ambiguous action space** — redirect, decompose, triage,
  prompt-authoring, adjudication. Each becomes a **typed agent-role** whose LLM backend is **swappable
  and router-chosen**.

## Reading the diagram

The five boxes are the orchestrator's cycle (`ORCHESTRATOR.md` → "Your loop, each cycle"). Inside each
stage, every component is tagged:

- **blue = deterministic rail** — code. Keep it predictable; determinism is the safety/auditability property.
- **amber, dashed = agent-role** — LLM judgment behind a typed contract; the model is swappable.
- **teal = delegated sub-agent** — the worker CLIs spawned in isolated worktrees.

The single left arc is the loop closing. What it carries back is the point: `feedback.py` relearns
**both** surfaces — `selection weights` (blue) and `role ↔ backend fit` (amber) — into the next cycle.

## Rails — deterministic, keep as code

The existing `keepalive_supervisor` cadence also has a post-merge action behind
`ORCH_SUPERVISOR_CLOSE=1` (default off). It reads up to `min(--limit, 30)` recently updated merged PRs, then selects agent PRs.
The `--stage2-plan` cadence uses the CLI default limit of 20. It executes at most
three acceptance gates and closes at most three explicitly linked, still-open source issues per pass.
It reuses `verifier_evidence` for a trusted exact-head/exact-merge PASS, or the
existing `runtime_ac` authoring and `runtime_ac_gate.recheck_merged` runner on a
disposable exact-merge checkout, with all merge-SHA CI green. Non-PASS or malformed
verifier evidence, missing runnable acceptance commands, changed evidence and scoped
or human holds refuse closure with counted reasons. The source issue and verifier
are refreshed before mutation. A PR comment records the rule and merge SHA; only a
confirmed closure writes an idempotent `supervisor-close` run/outcome and the existing
capability influence edge. These outcomes measure the closure action, not a new
implementation or durability judgment. A shared nonblocking state lock preserves
serial closure; failures leave other candidates available. Unset the flag to stop
future closures. This extends a deterministic rail, adds no role, and does not enable
redirect apply. `--stage2-plan` calls it on the existing cadence; `--close-verified`
provides the same bounded actor for the post-merge live acceptance check. Deployment,
flag enablement, the first real closure and the seven-day latency measure remain
separate acceptance evidence; unit tests do not establish those events.

Observer reports and tick-cadence rails retain invocation, fingerprint and finding-delta evidence,
but cannot earn delivery-usefulness verdicts. The existing selection exemption supplies the
classification, with explicit declarations for the event-driven propensity and redirect rails.
Historical observer verdicts remain in the append-only ledger as report-time `observer_noise`,
excluded from raw and weighted delivery rates. Usage prints `verdict n/a` and the value-chain
monitor's accepted consumer actions in its existing window, or `unmeasured` when unreadable.


`router` (selection) · `claims` · `capacity` · `provision` · `dispatcher` (transport) · `adapters` ·
`feedback` (the learner/store) · gates (`testgen_gate`, `local_verify`, `merge_guard`,
`runtime_ac_gate`, `frontend_verify` (Gate 1), `ux_review.gate_decision` (Gate 2 pass-requirement)).

The runtime-AC rail also has a non-blocking observation edge: keepalive ingest authors one
issue-derived shadow spec per new linked PR, and switch review consumes its existing Brain
completion events. Authoring extracts named tests, retains uncertain obligations as manual,
and records per-check confidence. Execution still requires the existing runtime/command
switches and an exact PR checkout. Ingest shares the panel's exact-commit provisioning rail,
uses a private disposable checkout, and attempts at most three executions per ingest across
all repos (failed checkout attempts also consume this bound). Remaining observations are
`planned/shadow_execution_budget`; checkout/cleanup failures carry per-target reasons in
`runtime_ac_checkout_errors` and increment `runtime_ac_checkout_failures`. Every disposable
checkout is removed after observation, including failed verification. Shadow specs never
implicitly enable merge enforcement or patch delivery outcomes. Coverage-only pytest options
are removed for named acceptance checks so test success and coverage policy cannot disagree.
A shadow spec with no executable check gets one when the PR changes source and Python test
functions (2026-12-17, `runtime_ac_gate.derive_pr_break`): the PR's own changed tests must fail
against the merge base, `break_premerge`'s fallback with a second caller. It lives in the
observation's copy of the spec only, its evidence rows say `derived_from: pr_tests`, a head with
nothing to derive is recorded once (`shadow_no_derivable_check`), and the ingest's slot counts
add `derived` and `derive_files_unread`. Kill switch `ORCH_RUNTIME_AC_DERIVED_BREAK=0`.
**A hollow finding reaches the PR's agent** (2026-12-17, `runtime_ac_hollow`, the drain of the
renewal probe's hollow-test rule). When the latest shadow evidence of an OPEN PR's current head
holds a deliberate break graded FAIL_HOLLOW, and keepalive works the PR (`agents:keepalive` plus
an `agent:*` label, no stand-down label), the ingest appends one checkbox per hollow check to the
live PR body behind a hidden `runtime-ac:hollow-task` marker. That is keepalive's own task intake
(visible checkboxes outside its managed block), so no new route; it holds nothing, because
closer-core merges through `merge_guard`, which does not count PR tasks. Open PRs now take the
shadow slots before closed ones (`shadow-open-first`): the first FAIL of 57 of 63 such PRs had
been observed after the merge. Routing outcomes print as `runtime_ac_hollow_tasks`; the pass number
(`runtime_ac_hollow.py --report`: of the first 10 routed PRs, how many a later head or the merge
recheck passes on the same break check) reads `_confirmed_hollow_tests`, the probe's own rule. Kill
switch `ORCH_RUNTIME_AC_HOLLOW_TASK=0`. The capability's value-chain row reads its steps past usable
from the same route (2026-12-19, owner decision "Count once the test is fixed";
`runtime_ac_hollow.finding_state`, one classifier for the row and the pass number): acted on is a
routed finding, success a later head or the merge passing the routed break check, a later head or
merge still hollow a terminal failure, and a merge whose recheck could not grade the break excluded,
never a failure. Until then those steps came from two October delivery edges, another consumer.

Durability sweep also rechecks existing issue specs on the exact merge commit, at most
three disposable executions per sweep. It reuses the runtime runner, compares deliberate
breaks against the merge parent, and records one `post_merge_recheck` completion event per
source issue and merge SHA, including UNRUNNABLE observations. Its candidates are every merged PR
the Brain recorded a delivery of (`durability_sweep.post_merge_candidates`: the verifier claims,
then the PR each merged row is looked up by), so a durability verdict, which replaces the
`PR #N merged` note a claim reads, never removes a PR from it; the claims that assign run credit
are not widened by it. Assertion failures comment
once with the transcript; tool/collection/manual-evidence failures remain UNRUNNABLE and
never reopen an issue. Transcript artifacts are hash-bound under the existing runtime-AC
spec directory; failed GitHub delivery retries from the event without executing again.
Resource exhaustion before the recheck finishes, including a command launch failure wrapped
by worktree cleanup, triggers the sweep alarm and leaves the candidate eligible for retry
on the next sweep. A cleanup failure after a completed observation preserves that observation.
`ORCH_RUNTIME_AC_REOPEN=1` additionally permits FAIL to reopen and label the source issue
`runtime-ac:reopened`; it defaults OFF and expires after 2026-10-27. Unset it to roll back;
comments remain. Existing runtime/command switches still govern execution. Switch review
prints `runtime-AC post-merge: rechecked N, failed F, reopened R, unrunnable U`. This remains
post-merge observation and adds no merge authority or delivery-outcome verdict.

Codex model and reasoning selection is also a deterministic rail: `execution_profiles` maps
the task and lane to an immutable profile, `router` records the selected profile, and
`dispatcher` passes its model and effort to `adapters`. Which model and reasoning level each
kind of work gets comes from ONE table shared with the hosted GitHub Actions runners
(`model_table`, a byte-identical copy of stranske/Workflows `.github/agents/model-table.json`,
2026-11-08): `adapters.MODEL_TIERS`, the single-model seats and the Codex task/offload profile
choices are derived from it, and a tier-only Codex run passes that tier's level. It is data
inside this rail, not a new stage or role, so the loop diagram is unchanged; the router's
selection step and its `mode` tokens are untouched. An explicit `--profile-id` on a
bounded offload or delegation chooses that exact profile; it does not create a new role or
change the feedback loop. Operator `ORCH_CODEX_MODEL_*` pins and `ORCH_CODEX_MAX_TIER` ceilings
continue through the tier adapter for automatic routes; the explicit profile stays exact.
Gemini catalog renames retain the pinned effort when the newest available family offers it.
When a fresh Antigravity quota poll reports the Gemini group exhausted and the separate
Claude/GPT group available, local routing can select an advertised third-party model through
the existing agy adapter. This fallback disables AI-credit overages and preserves explicit
authentication and shed decisions. Stale or incomplete quota data does not enable fallback.
The separate Antigravity partner pool is also a local routing candidate for suitable coding
work when a fresh Claude Code usage poll shows its weekly or five-hour quota exhausted, or
during the final 24 hours before the partner pool's weekly reset. The latter favors real queued
work without creating jobs just to consume quota. The route is distinct from Gemini and retains
both model-tier ceilings; an explicitly pinned offload is not redirected. The opener and
closer pass the `agy` route to the dispatcher, which rechecks availability before claiming.
Gemini tiers follow the other families' shape (2026-10-15): cheap/mid run 4 Hydrogen low/high (3.8 Flash
until the owner's 2026-11-15 decision; the Flash profiles follow `PROFILE_RETIREMENTS` to Hydrogen) and only
`full` runs the frontier model, Argon High, which replaced the Pro slot (agy no longer serves Pro 3.1;
the retired 3.1 profile follows `PROFILE_RETIREMENTS` to Argon High). Argon low/medium stay registered
and explicitly requestable. Argon bills ~1.3x Hydrogen per token (~2.7x after 2026-11-30), and since agy
1.5.9 every Gemini model draws one shared quota group (Orchestrator#1387), so routine tiers stay off it.

**A live full-tier Gemini split, Argon vs Carbon (owner, 2026-11-11).** `gemini_full_split.py` is
data inside the dispatch rail, not a new stage or role: `dispatcher.plan_dispatch` asks it for an arm
when a local opener `implement` run on the gemini seat has no model chosen and the tier ceiling still
allows `full`. The arm is drawn from a SHA-256 of the policy and the target (a retry keeps its arm) and
travels as `selected_profile_id`/`requested_model` with `profile_policy_version=gemini-full-split-v1`
and probability 0.5 on the run row; every other gemini implement run records `split_skip_reason`.
`gemini-4-carbon-high` is registered as an execution profile for this; automatic routing still keeps
only the tier's own model. Assignment stops at the spec's PR target (counted on GitHub by the
readout, `python3 src/gemini_full_split.py --readout`, which writes the count it reads), at a
`max_assignments` backstop if the readout stops, or at `end_ts`. A missing, malformed or expired
spec assigns nothing, so routing falls back to its normal path. The readout reports per arm the PRs,
merged, durable and broke-later counts and the pre-registered verdict; the cost leg is reported as
UNMEASURED because lane implement dispatches record no token usage.

**An offload run records which work it was for (2026-10-12).** Both capability readers key a run's
subject by a `subject_id` in its routing metadata, else by `runs.target`, and an offload's target is
`offload:<cwd>`. No offload run recorded a subject, so all 591 role-backend runs since 2026-09-01 were
one subject (`offload:/`, the tick's cwd) and each research-program directory another.
`dispatcher.offload` now records `subject_id` and `subject_source`: a registered research round's
subject first (the completion-identity path already keys a round-bound run that way), else the
caller's `subject_id` (`--subject` on the CLI), else nothing. A role passes its own target when it
names one work item (`feedback.work_item_subject`: `owner/repo#N`); triage ranks a batch and passes
none, and a lane agent's ad hoc offload stays unkeyed until its caller names the work. Prose never
supplies a subject. The data migration `runs.offload-subjects-2026-10-12` gives earlier runs the
same two keys from the same two structured links (the round, and the role run whose
`backend_run_id` is the offload); `feedback.py restore-offload-subjects` undoes it. On a copy of the
live Brain it keyed 1,214 of 4,461 offload runs (277 by round, 937 by role target, none ambiguous).
The loop diagram is unchanged: no stage, component or surface moved.

**A research document is durable when the findings it filed held up (2026-12-13, owner decision).**
A research arm writes a complete seven-phase episode (`research_subjects.record_round_result`), but
its durability phase stayed `pending`, so the pattern miner read every research episode as
`no_durable_result`. `research_subjects.judge_research_durability` now writes the verdict, in the
tick right after `durability_sweep`: an audit arm's filed issues (`finding_filed`, written live by
the Research Program at unit completion from its intake log), the merged PR GitHub says closed each
one (`record_finding_implementation`, source `github:closedByPullRequestsReferences`, a PR counted
only if it merged by the time the issue closed), and that delivery's swept durability. The strict
rule: any regressed fix fails the arm with that label, a finding closed not planned makes it
`abandoned`, otherwise one durable fix with nothing still pending (or 30 days passed) makes it
`durable`. The author decides none of those facts. The verdict is the run's `durability` completion
event under producer `research_durability`, which the export ranks above the `pending` one; route
learning (`outcomes.durability`) is untouched. Sweeps and verifications that file nothing stay
pending. Kill switches: `ORCH_DISABLE_STEPS=research-durability`, `ORCH_RESEARCH_DURABILITY=0`. The
loop diagram is unchanged: a new writer into an existing surface, no stage moved.

Complete collected evidence also crosses the existing dispatch transport rail. Gemini
offloads can carry the full prompt as one native NDJSON user message on stdin, using
a private temporary file rather than embedding evidence in shell or provider argv.
The adapter preserves the selected model, workspace isolation and timeout; transport
never truncates the packet or grants acceptance. The file is removed after each attempt,
including start failures and timeouts. Other agent transports retain their existing contract.

Determinism here is load-bearing: the claims/capacity/provision rails are what the "0 unsafe
delegations" guarantee rests on, and the gates guard terminal merges and must stay auditable. An
LLM verifier (a review panel) is a *supplement* to a gate, never a replacement for it.

**The guarantee's two ownership reads answer three ways, and unknown refuses (2026-10-04).** Before
`delegate_remote` labels a target, the tick asks `claims.holder` whether a local claim holds it and
`dispatcher._target_labels` whether GitHub shows it paused or carrying an `agent:*` label. Each read
can say "owned", "free", or "could not tell". Until this date "could not tell" came back as "free".
A failed `gh` read returned an empty label set, and the rail labelled two PRs that had carried
`agent:codex` for hours (Trend_Model_Project#5913, #5944), each in a tick that skipped a neighbour
for the same label. A held claim with unreadable meta returned None, and claim meta was rewritten
in place, so a read caught between truncation and write made an old live claim look stale. Now an
unknown answer refuses the target, with the reason in the plan, in shadow and live ticks alike, and
claim meta is replaced in one step (`claims._write_meta`). The tick headline prints
`label reads A answered, U unanswered (refused)`. Nothing is cached, so the next tick's read clears
a refusal as soon as GitHub answers. (No stage, component or surface moved; the diagram is
unchanged.)

**A refusal takes no delegation slot (2026-10-04).** The tick's per-tick cap
(`ORCH_MAX_REMOTE_PER_TICK`, default 3) used to count every row that reached `delegate_remote`,
refusals included. Discovery lists a closer item only when its PR already carries an `agent:*`
label, and lists closer items first, so the cap filled with refusals. Over the live period
(2026-06-15 to 09-02), 2,826 of its slots went to refusals and 25 to delegations, and 65 targets that
carried no agent label when first deferred were never examined. `tick.is_delegation` is now the one
predicate the cap, `production_reserve`, the rejected-role influence edge and the `TICK-PLAN`
headline consume. A second bound, `EXAMINED_PER_DELEGATION` (4) times the cap, limits the items a
tick examines, so a backlog of owned PRs cannot turn into unbounded label reads. Items the rail
refuses on their discovery labels are examined after the rest (`tick.examination_order`), so they
cannot hold a delegable item behind that bound. The plan and the headline print each bound beside its
count, and the deferred items' blocking quantity (`delegable`) beside the drainable one.
In an active tick the cap's deferrals are drainable only when at least one cap-filling label
applied; a failed POST still consumes the spend bound but leaves its target unowned to take its slot
again. (No stage,
component or surface moved; the diagram is unchanged.)

**The rejected-role edges written for refusals are deleted once (2026-10-05).** Before that change
the tick wrote its rejected-role edge for every row, and a refusal records no run. The Brain held 210
such edges. The tick logs place 208 of them in a tick that refused the target: 78 point at a run
nothing recorded, 25 were written before the run's first recording and linked by its back-fill, and
105 were written by later ticks that refused a target its delegation had left owned. Each says a role
was overruled by a run that never saw it. A one-time data migration in `feedback.py`
(`influence_edges.refusal-role-edges-2026-10-05`) deletes those rows and keeps an edge written within
300 s after a recording of its run. `runs.ts` holds only the latest recording, so the first is read
from the run's completion events. It selects only the tick's own rows: role, `remote:` target,
rejected, no capability, the tick's metadata hash. The 2 edges from delegating ticks stay. The
deleted rows are kept in the migration's marker, and `feedback.py restore-refusal-role-edges` puts
them back. `completion_event_health` orphans fall from 298 to 220. The rest are capability edges, so
`dry_seam_audit` still fails on them. (No stage, component or surface moved; the diagram is
unchanged.)

**The closer-PR review hooks run at the merge, not before a delegation (2026-10-05).** Discovery
lists a closer item only for a PR that already carries an `agent:*` label, and the dispatcher refuses
every such label, so the tick can never delegate one. It still ran three hooks on each: the
runtime-AC gate, the adversarial panel for a high-stakes one, and the adjudicator on their
disagreement. None could change an outcome, and nothing read the panel's result. In the 30 days to
2026-10-06 they wrote 1,243 runtime-AC gate events for fleet PRs, every one `skipped`; 851 were shadow
ticks re-examining four PRs that merged on 2026-09-18, from a backlog not refreshed since. The
adjudicator hook recorded 1,777 selector events and matched no case, and the panel would have
re-reviewed the same head on every hourly tick. The
tick now sets closer items aside unexamined: they are named in the plan (`closer_not_examined`), counted on the
TICK-PLAN line, and kept out of research. Their hooks run at the decision a closer PR faces, its
terminal merge. `merge_guard` already ran the runtime-AC gate. It now gives a high-stakes PR the panel,
with the risk label read from the source issue because no fleet PR carries `risk:*`. The panel is
judged once per (PR, head SHA) by `adversarial.review_at_head` and stays advisory, behind the same
flag. The adjudicator is consulted only on a conclusive disagreement. The memo key is a hash over
the head, so a moved head is never shown an old verdict. Only PASS and BLOCKED are reused: an
INCONCLUSIVE panel is a shortfall, and reusing it would forbid its own re-run. A worktree at any other
commit is refused, and nothing is recorded. The Brain keeps the verdict and hashes; the findings
live in a hash-checked artifact beside it. The closer lane, which merges fleet PRs itself, reaches the
same entry through the advisor's `HOW_TO_USE` (`adversarial.py review --target … --head …`).
The panel moved from the Delegate stage to the Monitor + verify gate, so the diagram draws it there.

**The panel is on by default for eligible high-stakes merges, after the merge, with one reviewer
and a consumer (2026-10-12).** `ORCH_RUN_ADVERSARIAL_REVIEW=0` prevents new panel runs.
Scheduling requires determinable high-stakes status, an exact head, passing merge gates, and a
successful merge. A retrospective concept test replayed the panel on the 33 high-stakes agent PRs merged
2026-07-07..10-05, each at its final head in a checkout holding only that head's ancestors. Both PRs
that later broke were BLOCKED with the defect named; BLOCKED PRs were later broken or repaired 6 of 16
times against 1 of 14 PASS. Three mechanism defects came with it. Vibe vetoed 30 of 33, so the
two-seat panel was gemini's verdict paid twice. Reviewers ran write-capable in the tree they judged:
one edited the code the next reviewer vetoed, another left HEAD on an older commit. And nothing read
a BLOCKED verdict. The owner decided: on by default, advisory, one reviewer, and a consumer. So
`merge_guard` defers the panel past the merge and starts it detached
(`adversarial.spawn_post_merge_panel`): the merged head is the head it judges, and a ~13-minute
panel inside the merge call would stall the lane. The seat goes to ONE reviewer the router chooses on
the `review` route (`adversarial.choose_reviewer` over `router.select_agent`: ability, then capacity
and load, with exploration re-testing the others), never the change's author agent, vibe only when
nothing else is selectable. A reviewer that returns nothing or changes the tree is replaced, up to
three. The tree is checked after the panel as well as before, and a changed tree is restored with its
verdict discarded. A BLOCKED verdict files one follow-up issue in the target repo
(`adversarial.file_followup`), idempotent per panel key, and closes the PR's still-open source issue so
it is not left hanging. The checkout is the actual squash merge commit; the original PR head remains
its memo and follow-up key. Explicit reviewer sets also exclude authors and retain INCONCLUSIVE
when coverage is lost. Unavailable confinement dispatches no reviewer; the existing write boundary
protects sibling checkouts, live home state and Git metadata. Dirty or untracked review trees are
refused, restoration is verified before retry, and failed source closure is retried independently
of the already-filed follow-up. Selection stays a rail; only the reviewer's judgment is a role.

**The merge goes to the main its CI tested (owner, 2026-11-27).** On `pull_request`, ci.yml checks out
GitHub's test merge, the PR head merged into main as main stood when the run started, so a green PR run
already tested the change with main, but only with that main. `ci_tested_merge.tested_merge` reads which
merge the newest green PR run checked out (the `+<sha>:refs/remotes/pull/N/merge` fetch in its job log).
`merge_guard`'s command line (not closer-core's in-process call) then compares main with that tested base:
`fresh` (behind 0) and `exempt_drift` (only workflow-template syncs and collection-floor reconciles that
touch none of the PR's files) merge; `stale` blocks, merges main into the branch itself (GitHub
update-branch, a merge, never a rebase), and asks for a re-run on the new head once its CI is green;
`unmeasured` never blocks and says why. The line prints the blocking and drainable counts together
(`behind 2 since CI tested this head (non-exempt 1, drainable 1 ...)`); `--allow-stale-base` opts out.
Measured on #1508: its last PR run tested its head on c29e953e, main gained one template sync (disjoint)
before the merge, and the merged tree differed from the tested one by exactly that commit's files.
The same reading lets `orch-mirror-sync.sh` deploy a main commit on the PR run that tested its exact
tree (`ci_tested_merge.py deploy-reuse`), or on that run when the commit is only a `.verify-floor.json`
reconcile on top of such a commit, instead of waiting for main's own run (c29e953e/#1509 qualified).

The adapter also decides each codex run's writable boundary. A run whose job is to commit (a
dispatch from `plan_dispatch`, or an experiment arm) gets `--add-dir` for exactly its linked
worktree's git dir, plus the canonical clone's `objects/`, `refs/` and `logs/`
(`adapters.codex_worktree_git_roots`). Since codex 0.158 that git dir is read-only under
`workspace-write` even inside a broader writable root, and the 2026-10-04 batch could not commit
in place. Offloads, read-only runs and the outer-seat bypass get nothing, and the clone's `config`
and `hooks/` are never granted. No stage, component or surface moved, so the diagram is unchanged.

That grant leaves one residue: the private git dir's `commondir` and `gitdir` pointer files are
writable by the run, and the tool later runs git in that worktree itself, outside any sandbox
(the push record, the redirect sweep's `watch`, `exp_abcd.collect`, `provision`'s reuse check and
`dispatch`'s status). Those reads go through `worktree_git.run` (2026-10-11). For a worktree under
`provision.WORKTREES_DIR` it checks the `.git` file, `gitdir`, `commondir` and the absence of
`config.worktree` against the clone `provision` derives (`canonical_path(repo)`, or the clone the
worktree's name belongs to). A mismatch refuses without starting git and names the file and the
clear path, which is removing the worktree and re-provisioning it. A match runs git with
`GIT_DIR`, `GIT_COMMON_DIR` and `GIT_WORK_TREE` pinned to those known paths and with
`core.fsmonitor` and `core.hooksPath` disabled; other paths (offload cwds, `local_verify`) get the
two `-c` flags only. `ORCH_WORKTREE_GIT_GUARD_DISABLED=1` restores the old commands. It is a rail
hardening inside existing stages, so the diagram is unchanged. Each refusal is also appended, best-effort and
without changing it, to `$ORCH_STATE_DIR/worktree-git-refusals.jsonl` (time, worktree, pointer file,
reason, caller), and the weekly `switch_review` prints the window's count and latest worktrees as an
FYI line, zero included, beside the `skip-git` lines the out-of-repo `lane-worktree-gc.sh` now writes
when a removed worktree's `.git` names a canonical outside the known homes (2026-10-11); that is a
feedback surface on an existing sweep, so the diagram is still unchanged.

**An offload's caller can bound where it writes, whichever agent runs it (2026-10-11).**
`dispatcher.offload(write_boundary={"protect": [...], "allow": [...]})` lets the run write nowhere
under `protect` except its own cwd and the `allow` roots, and never in a `.git` beneath them. codex
is held by its own sandbox, with one `--add-dir` per root. cursor, agy, vibe and claude have
no sandbox, so they run under a `sandbox-exec` profile (`adapters.seatbelt_write_profile`); cursor
and agy also get the roots as `--add-dir`, because their file tools keep to a workspace. A boundary
that cannot hold (an empty `protect`, a broad root, codex's seat bypass, no `sandbox-exec`, or a
nested seatbelt) refuses the run with exit 2 (`adapters.write_boundary_unenforceable`). Without a
boundary every argv is unchanged. The research program's driver is its first caller: from
2026-09-06 to 10-04 its 232 workers (cursor 144, gemini 50, codex 36, vibe 2) all ran with the
program's own code directory writable. No stage, component or surface moved, so the diagram is
unchanged.

**Muse Code is a subscription-login backend and a routine LATE seat (owner, 2026-11-11).** Meta's
`muse` CLI joined the delegated sub-agent band on 2026-10-15 (issue #612) as a backup-only seat in
`router.BACKUP_AGENTS`, held out while its billing and readiness were unknown. Both were since resolved
(the login bills the subscription; hosted runs were proven 2026-10-16/17), so it now sits in the
`implement` and `review` route tables as a `late` entry, chosen after the non-late lanes, and is an
ordinary candidate for its declared roles and for the adversarial reviewer pool.
**aider was removed from the fleet on 2026-11-11 (owner).** It had been backup-only since 2026-06-21,
no working install existed after 2026-11-05 (47 of 47 starts failed), and it was never auto-selected.
Its route entries, capacity seat, profile and pool, adapter, credentials and labels are gone, so
`router.BACKUP_AGENTS` is empty; the guard stays for any future backup seat. Read-side parsers that
attribute HISTORICAL runs and branches (`keepalive_outcomes`, `feedback`) still recognise the name, and
`execution_profiles.profile_identity` keeps its one-line Closer-worker refusal, which the hosted
verifier's correction reader mirrors.
**A capacity hold applies to callers that name an agent (owner, 2026-11-29).** `dispatcher.offload` refuses a seat
that `capacity._shed` holds (exit 2, `refused: capacity_shed`, no run recorded) and says what holds it and when it
clears; the router already skipped it, but the closer's evidence collector, host runner and CLI judge fallback named
codex and spent the owner's Codex reservation (shed to 2026-12-04 06:42:25Z) anyway. Only the call that clears a hold
passes `allow_shed=True`: `rate_incidents.probe_billing_holds`, whose answered probe is the billing hold's drain. The
closer now asks the router for those agents (`closer_core.routed_agent`) and skips held families in its fallbacks.

**Cursor's capacity seat reads its real quota (owner, 2026-11-29).** `~/.codex/bin/cursor-usage-poll.py`, run by
the 10-minute `usage-poll.sh` beside the Codex, Claude and Gemini polls, reads Cursor's own dashboard API
(`aiserver.v1.DashboardService/GetCurrentPeriodUsage`, the source of the app's Plan & Usage view) with the
`cursor-agent` CLI's session, refreshing it once with `cursor-agent status` on a 401; the token is never
printed or stored. It writes `usage-poll/cursor-usage.json`: the Auto ("Cursor Models") and API ("Other Models")
bucket percentages and the billing-cycle end. `capacity.cursor_polled_state` sheds cursor only when both
buckets are at 100% (`--model auto` spills from Auto into API; on-demand spend is off), warns when Auto
reaches `WARN_FRAC`, and prints both percentages with the reset date. A missing, stale or past-cycle poll
falls back to the earlier "ok, 429-shed authoritative"; a 429 shed file still wins.

Muse's capacity seat is `metered` (`capacity.AGENTS["muse"]`) because the subscription is a constrained
allowance, while its immutable execution-profile pool remains `flat`; the latter is a pool classification,
not a price claim. There is no usage API, so observed local accounting never claims Meta's reset epoch and
429-shed is authoritative. **The credential is the CLI LOGIN, never an API key.** `META_API_KEY` always overrides that login, and a
Default-Project key metered pay-as-you-go: measured on the live console, two capped execs under it put 8
requests and 81.5k input tokens in the pay-as-you-go ledger (the key the login itself mints, in the
`Muse Code` project, is untested), while a 30-request keychain-login run moved only the
subscription meter (under 1% to 1%) and added nothing there. So `_agent_runtime_prelude("muse")` unsets the
variable by name, and `adapters.auth_health("muse")` reads that record so `capacity._classify` sheds the seat when the login is
missing or has no active subscription (an unreadable record is not a failure). Meta documents the credential
order as the env key, then a stored key, then the stored browser session; whether a stored key can coexist
with the login is unverified, so the gate admits only an OAuth login record and refuses any other mechanism.
`agent_auth_check` counts the seat usable only when the login records an active
subscription (`subs_active`), reading the file's shape without logging credential values. The child uses
an isolated `HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_CACHE_HOME`, `XDG_STATE_HOME`, and temporary
runtime state. The pinned `MUSE_AUTH_PATH` aliases only the existing login record; on macOS, the private
HOME's `Library/Keychains` aliases only the existing OS credential-store directory. A genuine native
trial authenticated with this one directory alias after private HOME alone failed. Personal Muse
settings are not linked. This isolates normal HOME/XDG config discovery; it is not an OS denial of
arbitrary absolute-path reads. An outer read-deny experiment blocked private files but broke Muse's
inner shell sandbox, so that unsupported nested arrangement is not used.
The argv is headless with
the sandbox ON (`--disable-approval`, never `--yolo`), without the owner's personal Claude/Codex rules
(`--no-foreign-personal-context`) and without a session log. Synchronous offloads and direct adapter calls pass prompts through a private
`--prompt-file`, native Muse JSONL durable-bound terminal parsing is the only accepted result format (not
the MSP protocol schema), and `--max-model-steps` bounds one invocation. A write boundary is REFUSED for muse
(`adapters.write_boundary_unenforceable`): it already runs in its own sandbox and a seatbelt profile around
it is an unproven nested seatbelt. Muse emits no token or usage field (37 `--json` events inspected) and the
console lags up to an hour. The seven-column `costs` table therefore stays unchanged: its Muse row uses
non-null `0.0` only with `source=imputed:subscription`, while the keyed
`muse_subscription_usage` extension records the actual invocation count, raw exits, wall seconds, and a
locally observed rolling five-hour window whose provider reset remains unknown. This is neither measured
dollars nor a free seat. A TSV per-exec audit row remains available through `dispatcher._record_muse_usage`
(`~/.codex/bin/muse-usage.sh`). Remote (CI) Muse is NOT part of this: a runner can only authenticate with the key, which bills
pay-as-you-go, so Workflows#3918 and #3919 stay parked. The sub-agent band lists one more backend; no
stage, rail or feedback surface moved. Native execution evidence and the post-merge provider verdict remain separate acceptance gates.

**No agent run is given a workspace that is or holds `/`, the home dir or the control plane
(2026-10-05).** A run's workspace is where it may write. codex makes `--cd` a write entry of the
run's own permission profile, so `writable_roots` cannot narrow it. agy's `--add-dir` is its write
guard. cursor, claude and vibe have no sandbox and work in the process cwd. The tick runs from
launchd with cwd `/`, and a role offloads with `cwd="."` unless it has a worktree, so 1,521 offloads
ran in `/` from 2026-07-10 to 2026-10-02 (gemini 1,279, cursor 224, codex 18; 1,513 were redirect or
triage role runs), each able to write the whole disk. `adapters.broad_workspace_reason` is the one
predicate. It refuses `/`, the home dir, `~/.codex`, `~/.claude`, the state dir, the local runtime
and the exec mirror, and any directory containing one of them. It compares the spelling and, for
case variants, the directory identity. `dispatcher.offload` replaces a refused workspace before
isolation with a fresh scratch directory under `$ORCH_STATE_DIR/scratch-workspaces`
(`adapters.agent_workspace`). The run still starts. The relocation goes to stderr, the dispatch log,
the agent's prompt, the result's `workspace_relocated` and the ledger's `workspace_relocated_from`.
`plan_dispatch` skips a refused provisioned worktree like a provision failure, because a committing
run cannot work in scratch. `build_command` refuses to emit one for a writable codex run or for agy.
That backstop covers only the argv it builds, and two spawners never call it. The A/B evaluators
(`exp_abcd._eval_command`, shared by `evaluate` and `ux_review`) are started by `Popen` with no cwd,
so in the tick they ran in `/`; agy's `--add-dir` named the module directory, which in the mirror
is the dispatcher's own code. Each evaluator now `cd`s into a scratch workspace of its own, and agy
is granted only that. Experiment arms (`exp_abcd._spawn`) and `adapters.dispatch` refuse a broad
workspace for every agent, because cursor, claude and vibe have no argv workspace to check, and a
synthesis resume with a blank worktree is blocked rather than run in the caller's cwd. The
predicate also names every home's default state dir and mirror (a sandbox may move `$HOME`) and,
on macOS, each anchor's `/System/Volumes/Data` firmlink path. Empty scratch directories older than
a day are pruned (`os.rmdir`, so anything an agent wrote is kept). The in-process tests replace
every spawn and store write with a failure, because a regressed guard reached the real ones once.
(No stage, component or surface moved; the diagram is unchanged.)

The dispatcher's agent prelude moves `XDG_CONFIG_HOME` into each agent's runtime, and gh honours
it. Until 2026-10-04 an agent whose dispatcher exported neither `GH_CONFIG_DIR` nor `GH_TOKEN` (a
delegate or offload started from a session, a lane or the check-in runner) read an empty config
and stopped at "gh auth login" before asking the keyring for a token. Agents the tick starts were
never in that state: `orchestrate.sh` exports both and the dispatcher passes its environment
through, so they also carry the tick's `GH_TOKEN`. The prelude now pins `GH_CONFIG_DIR` to the
directory the dispatcher's own gh reads, by gh's own lookup order (`dispatcher.gh_config_dir`).
Relative paths are anchored to the dispatcher's cwd before the child changes directory. The agent
therefore uses the same config; authentication also requires access to that config's credential
store. The pin is a path and adds no token to the agent's argv or environment, and every other
tool keeps the redirect. It works in both directions: gh's own writes (`auth logout`, `auth
switch`, `config set`) from an unsandboxed agent reach that config and keyring entry too, as they
would from the dispatcher's shell, so a guard refuses them inside a dispatched agent (`dispatcher._gh_guard_exports`, owner decision 2026-10-05): `auth logout|login|switch|refresh`, `config set` and `alias set|delete|import` exit 77, every other gh command runs. A wrapper first on PATH is not enough, because a login shell (codex's `zsh -lc`, cursor's shell) re-applies the owner's PATH; the same check is also a `gh` shell function that bash reads from `BASH_ENV` and zsh from a proxy `ZDOTDIR` whose files first run the owner's own dotfiles. It is bypassable on purpose by gh's full path. No stage, component or surface moved, so the diagram is
unchanged.

**The detached wrappers name the interpreter of their own python steps (2026-10-05).** The dispatch
and experiment wrappers are `bash -lc` strings that end with python steps: the claim release and the
completion record. Those steps were spelled `python3`, so the login profile picked the interpreter,
and its pick depended on the launcher. Codex Desktop exports conda's variables (`CONDA_SHLVL=1`,
`CONDA_PREFIX`) into every command it runs. With those set, the profile's conda hook took base as
already active and left an older `~/anaconda/bin` first on PATH. That directory's `python3` is an
unsigned x86_64 interpreter from 2016, and macOS kills it at exec. All 31 `rc=137` dispatch runs
show this signature, both steps killed at exec. 27 of the 31 were launched from Codex Desktop
threads (the other 4, in July, left no launcher record), and 0 of the 35 launched from Claude
sessions (33) or `codex exec` (2) died. The 3 Codex Desktop launches that went through `launchctl
submit`, which starts from a clean environment, also survived. The steps now run under the
interpreter running the dispatcher (`adapters.wrapper_python`), and the marker's `release_rc` counts
any later kill. The marker still precedes the completion step, so a step that dies for any other
reason still leaves latency and exit status to backfill. (No stage, component or surface moved; the
diagram is unchanged.)

**An offload's verdict comes from what the agent said, not what it read (2026-10-05).** An offload
fails with exit 70 when the agent reports the `OFFLOAD_INCOMPLETE` marker, and the dispatcher looked
for it anywhere in stdout. A codex run's stdout is its `exec --json` stream in every mode but
`assess`, so it also holds every command the agent ran and every file it read, and the repo-audit
skill's references quote the marker. 30 of the 51 codex offloads recorded as exit 70 carried it
only in command output, all 30 ending `turn.completed`. 16 of them reached the learners as FAILs
and 6 as not-useful `offload` verdicts, and the research program retried their units. For a run
whose argv asked for the stream, the dispatcher now reads only the agent's last message
(`rate_incidents.codex_agent_messages`), where the 12 runs that said the marker said it. A stream
with no message fails as `agent returned no message`. Text output is read as before. Recorded rows
are not rewritten. (No stage, component or surface moved; the diagram is unchanged.)

**An offload's log and run_id are claimed together (2026-10-05).** `dispatcher.offload` read
`time.time_ns()` once for its log name and again for its run_id, and on macOS that clock moves in
whole microseconds, so two offloads started in the same microsecond in one process could share
either name. In the capacity ledger, 4 of the 4,517 offload logs were written by two runs each, and
3 run_ids were carried by 7 runs. A shared log holds both run headers before either run's output, so
the reconcile pass read nothing for one run and both outputs for the other. A shared run_id is one
Brain `runs` row, and the second run replaced the first. `dispatcher._claim_offload_log` now creates
the log with O_EXCL, moves one nanosecond on past a name already on disk, and builds the run_id from
the same number. The name keeps its `offload.<agent>.<ns>.log` shape, and each of the two names
gives the other. Recorded rows are not rewritten. (No stage, component or surface moved; the
diagram is unchanged.)

**A shed seat names what clears it (2026-10-05).** A seat is shed by a marker that
`rate_incidents.ensure_shed` writes with an expiry, an incident and a category, and until this date
`capacity` printed "observed 429 / rate-limit shed flag set" whatever the marker held. One pure
reader, `capacity.shed_marker`, now serves the gate, its reason and the weekly `switch_review`. The
reason names the expiry (UTC), the incident and its category, and says the first capacity read
after the expiry clears the seat. A marker with no readable expiry says it is manual and names the
path to remove, and an unreadable one still holds. A codex refusal's stated reset sets the expiry,
read only from codex's harness error events (`rate_incidents.provider_reset_at`, used by every
recorder of a run). Until then the offload recorded no reset, and two refusals of 2026-09-25 that
named Sep 28 shed for the 6 h cooldown. Since 2026-11-12 gemini (agy) and muse refusals set it
too, each read only from an authoritative refusal line: agy's Go-duration `Resets in …` (any of
h/m/s, plus days; `45m0s` had fallen to the cooldown) and muse's `usage window resets at <ISO
time>` (a weekly exhaustion had re-admitted the seat every 6 h). `switch_review` names every marker, FYI only, and flags one
placed by hand that has held its seat past 14 days, or an expired one still on disk. (No stage,
component or surface moved; the diagram is unchanged.)

**Repeated lane decisions are reported by the weekly review (2026-11-17).**
`switch_review.stuck_lane_targets` reads the last 200 lines of the opener-core and closer-core
round journals. An identical action and reason/error for a target across at least six consecutive
rounds spanning an hour is SUSPECT, except explicit parked, complete and `held:` skip decisions.
A changed decision or an absent target drains the streak. The JSON and readable weekly artifact
carry the count and every suspect; unreadable journals remain unknown rather than
zero. This is an FYI feedback surface only: it changes no lane, raises no owner question and
initiates no action. The loop diagram records the same read-only journal connection.

**Loops that alternate are reported too, and deliberate repetition is counted apart (2026-12-05).**
The identical-decision streak missed closer targets whose decision alternated between two judge
questions every round (Fine-Art-Archive#927 and three more, about 400 judge calls each), while the
five printed rows were all deliberate: park-triage probes and the opener's `already-pr_linked`
hand-offs. A target judged in at least six rounds since its last effect action
(`STUCK_EFFECT_ACTIONS`; an unlisted action counts as no effect), over at least an hour, is now
SUSPECT as `judged-no-action`. The judged rounds need not be consecutive: rounds without a judge call
do not reset the count, because a target re-judged on every push with nothing acted still spends
judge calls for no effect. A target that the identical-decision streak already reports keeps that
row and gets no second `judged-no-action` row. `already-pr_linked` and `probe` rows in phase
`park-triage` are excluded and printed as one "repeating on purpose" count per lane and action, and
every suspect is printed.

**Open PRs no lane has named are reported by the weekly review (2026-11-18).** The stuck-target
check above only sees what a lane already decided about. Four PRs sat idle 4 to 23 days because no
lane ever adopted them: an `automation_run` branch no lane owns, a keepalive PR left after
keepalive stood down, a Template PR (Template was outside `backlog.SUPPORTED_REPOS` until it joined
on 2026-11-24) whose issue link is cross-repo, and a PR whose issue is paused. None of them entered a journal, so nothing
reported them. `switch_review.unowned_open_prs` collects every target the opener-core and
closer-core journals named in the last 72 hours by streaming each complete journal without a line
limit, lists open PRs in each supported repo, and flags
a non-draft PR when neither its number nor any issue it closes was named and it has had no commit
for 24 hours. `sync/workflows*` branches (Maint 71, already in the canary section) and dependabot
PRs younger than three days (their own automerge) are skipped; PRs with a closer hold label are
listed apart and not counted; `automerge`, `agents:local-loop` and `agents:keepalive` labels are
shown on the row, since an idle day on those routes is a stall too. Unreadable or malformed journals make the
section unknown before any GitHub read, because without them every PR would look unowned; a repo
whose list fails, or still has pages left after 40 pages of 25 PRs, or returns a page cursor that
does not advance, is named as unmeasured. So is a PR whose labels or closing links are missing or
run past one page, or whose one requested commit (`commits(last:1)`) is not its `headRefOid`,
since idleness is read only from the head commit. The
weekly CLI computes it and `review()` does not run it; `ORCH_UNOWNED_PR_SCAN=0` turns it off, as
the test suite does. Like the stuck-target section it is FYI only: it changes no lane, labels
nothing and raises no owner question. The loop diagram records the connection.

**Evidence acquisition and the daily range slot are retired (owner decision 2026-12-23).** Neither tick
step runs. The feeder never routed any work; the slot launched nothing in 90 days, because the opener starts
range-typed issues itself. `capabilities.DECLARED_RETIREMENTS` holds the numbers and the restore steps.
`range_lane_rollout.py` stays as the library the codemod-campaign trial launches through, and those runs
credit `codemod-campaign` alone. The two notes on these rails, below and under "Range-lane population from
opener-core", describe the retired design.

**Evidence acquisition routes to a consumer, live by default (2026-12-06; retired 2026-12-23).** The owner decided:
"pass it candidates from the tick, wire a reader for its routed output, and turn
ORCH_EVIDENCE_ACQUISITION on". `evidence_acquisition.py` is a rail: it obeys `capabilities.unblock()`
(it never re-decides `feed`) and names every gated capability short of its threshold in one bucket
(`short_of_threshold`: feedable, held by failures, unencoded, `unacquirable` when the gate requires
an observation run records cannot supply, unevaluated, or held by a default-off switch with the flag
that would lift it). Only when something is feedable does the tick's `--candidates-from-backlog` read
the backlog, through the range lane's own loader; an unread backlog prints `candidates unread`, never
`candidates 0`. Each feedable capability needs an entry in `evidence_acquisition.CONSUMERS`, whose
`accepts` is the consumer's own filter; one with no entry is reported `unconsumed` and never routed.
The one consumer is `range_lane_rollout.build_rollout` (`--evidence-plan`): routed targets go first in
its backlog, the assignments they become carry the `evidence-acquisition` capability id, and
`feedback.record_run` writes the influence edge the value-chain monitor counts as acted on; a
dispatched routed target also fires an `evidence-acquisition` success heartbeat. The rail itself
launches nothing, so the switch spends no capacity: launch still needs the range lane's triple guard.
`ORCH_EVIDENCE_ACQUISITION=0` reverts to plan-only. A plan older than `ROUTED_MAX_AGE_S` (one constant,
read by producer and consumer) is refused by the consumer. The loop diagram records the connection.

**Capabilities not succeeding on preliminary evidence become owner questions (2026-12-04).** Unlike
the two FYI sections above, this one ASKS, because the owner asked for it: "check capabilities that
don't appear to be succeeding after preliminary evidence arrives and force a conversation with a
human about options for improving them." `capability_improvement.section` runs in the weekly CLI
after both of its inputs. It flags a value-chain row whose chain moved far enough to be evidence and
then broke (at least 10 usable and 5% or fewer acted on; at least 10 acted on, no outcome, and fewer
than half still able to resolve; at least 3 outcomes and no success), and a lane hook whose invoke
arm, with both arms at 15 judged or more, does no better than its hold arm. A row that never moved is
not flagged: that is wiring or measurement, which the monitor's first break already names. Each
flagged item becomes one `capability-improve:<capability>[@<hook>]` owner question through
`feedback.record_owner_question`, default "keep collecting; no change", auto-ratified after 7 days.
At most 2 are raised per 7-day window (largest evidence first; the rest are printed as held), a key
with an open question is never re-asked, and a closed one is re-asked only once its evidence count
has doubled, read from the last ask's `run_id`. Questions alone reach no one (9 of 118 were ever
answered), so the session-start owner-question surface (next paragraph) lists them first, and its
brief and carry-out procedure is `docs/CAPABILITY_IMPROVE_PROCEDURE.md`. The weekly Claude task
`capability-improvement-conversation` did this until 2026-12-15; it ran unattended, recorded 0
answers in 2 runs, and is paused. The tick passes `--raise-improvement`;
`ORCH_CAPABILITY_IMPROVE=0` turns the check off, as the test suite does. The loop diagram records
the connection.

**Open owner questions reach the owner at session start (2026-12-13).** An owner question is
answered only where AskUserQuestion works, which is an interactive Claude session with the owner in
it. Unattended runs, the retired weekly conversation task among them, cannot ask. On 2026-12-13, 13 of 129
questions had ever been answered, every one by the session that raised it, and 93 had expired
unseen. So a Claude SessionStart hook runs `feedback.py questions --session-start`. In a top-level
attended session it prints at most 4 open, unexpired, undeferred questions (one AskUserQuestion
call): switch and capability-improve questions first, then the soonest expiry. Each comes with its
default, its options and the two commands that record the outcome: `answer`, or `questions defer`
when the owner skips it. A deferred question keeps its default and is not listed again. It prints
nothing outside Claude Code (no `CLAUDECODE=1`: Cursor's agent runs the same hooks), in an
unattended session (`claude -p` sets `CLAUDE_CODE_SESSION_ATTENDED=0`), or with
`ORCH_OWNER_QUESTION_SURFACE=0`. `CLAUDE_CODE_CHILD_SESSION` is not a refusal: the desktop app sets
it for the owner's own top-level sessions too, and while the first version refused on it
(2026-12-13 to 2026-12-15) the surface reached no owner session. The block itself tells a session
nobody is typing in (a side session, a scheduled run) to ignore it. Each hook run is counted by its
result in `$ORCH_STATE_DIR/owner-question-hook.json` (offered, week full, nothing open, refused with
its reason), and `--funnel` prints those counts, so a gate that refuses every session shows as a
refusal count instead of as a quiet week. On a locked Brain the hook waits 5 s to read and 4 s to record
(`OWNER_QUESTION_HOOK_*_TIMEOUT_S`, inside the hook's 15 s), and it waits once for each: it reads
through a read-only connection with no schema step, and when the queued records cannot be written
this run's record is queued too instead of waiting a second time (the live check on 2026-12-17,
before that, took 10.8 s under a held lock). A wait cannot cover a lock held for minutes: the
session transcripts show 9 of 184 hook outputs "unreadable (database is locked)" from 2026-12-15 to
2026-12-17, all between 00:00 and 00:04 UTC on 2026-12-17. So every live read also saves what it read
(`$ORCH_STATE_DIR/owner-question-surface-snapshot.json`), and a run that finds the Brain locked lists
that snapshot, marked "as of HH:MM UTC; the Brain was busy", when it is under 6 h old
(`OWNER_QUESTION_SNAPSHOT_MAX_AGE_S`). Answering or deferring a question deletes the snapshot, so an
answered question is never listed from it; with no fresh snapshot the run still prints "unreadable".
A `surfaced` record the Brain refuses waits in `owner-question-pending-events.jsonl` with its own
time, and the next run that reads the Brain writes it first; the funnel's hook line prints
`surfaced events queued N`, so a listed question waiting there is not missing from the pass number.
The owner's attention is capped at 8 asks
(answered or deferred) per rolling 7 days, `OWNER_QUESTION_WEEKLY_ASKS`. The measured raise rate
is 5.5 a week and 19 in the busiest week, and the cap costs at most about 24 minutes. The cap
counts and drains over the same window constant, and a full week prints when its next slot opens.
The Brain table `owner_question_events` records `surfaced` (per question and session) and
`deferred`. `feedback.py questions --funnel` prints the pass number: the answered share of the
questions the surface LISTED to a session since `--since` (default: the first `surfaced` event),
whenever they were raised, read once 10 are resolved. Before any listing it prints NOT MEASURABLE,
never 0%. Until 2026-12-16 the population was questions RAISED since then. That left out the
questions already open when the surface started, so the first owner session it reached answered 4
and the number still read 0 of 10. `--since 0 --raised` is the baseline (13 answered of 124
resolved, 10.5%). Nothing blocks on any of it: every question still ratifies its default at expiry.

**What an agent prints passes one mask before this tool writes or returns it (2026-10-06).** While
gh was broken for dispatched agents, agents fetched a GitHub token another way and printed it, and
the dispatcher kept it wherever it keeps what an agent says: a vibe offload's stdout went into a
world-readable dispatch log and back to the caller, whose driver saved a copy, and two experiment
arms printed it into logs the detached wrapper fills straight from stdout. `credential_redaction`
holds one shape list (GitHub, `sk-` keys, Slack, Google, AWS, LangSmith, JWT, bearer and basic
headers, URL passwords, upper-case `*_TOKEN`-style assignments, PEM keys) plus the exact value of
the gh token file. `dispatcher.offload` masks before it logs or returns. The completion step a
detached run's wrapper already runs (`ledger_reconcile complete`) masks that run's own log segment
in place, for runs started from 2026-10-06 only. The experiment and UX-review panels mask their
output file before parsing it into the Brain. A mask is as long as what it hides, so an in-place
edit moves no byte another writer is still appending after. The agent CLIs' own transcripts
(cursor, agy, vibe, codex rollouts) are written by the CLIs and stay out of reach. A weekly FYI
section of `switch_review` counts the files under the dispatch-log and agent-runtime directories
holding the token's exact value or a GitHub-minted token (its own checksum holds), and edits
nothing. (No stage, component or surface moved; the diagram is unchanged.)

**The tick watchdog is infrastructure around the loop, not a stage of it** (`tick_watchdog.py`,
2026-10-02). launchd starts no tick while one runs, so a tick that never ends is a gate with no
drain, and everything that could report it runs inside the tick: for 5d20h from 2026-09-26 the
symptom was silence. The tick's first lines arm it as a separate process in its own session. It
reports a command past 90 min or a tick past 3 h with the exact `kill` that frees it, and is
report-only by the owner's decision. It is deterministic code, so a rail by the definition above,
but it selects nothing, gates nothing and feeds no learner. The diagram draws it as the rail along
the right edge: beside every stage rather than inside one, because it runs outside the tick.

## Agent-roles — judgment, typed contract, swappable backend

A role is defined in `roles.py` as `Role(name, route_as, eligible_backends, mode, build_prompt,
validate)`. `route_role(role, cap)` reuses `router.select_agent` restricted to the role's
`eligible_backends` (RESERVE seats — claude — excluded by default, allowed only as last resort or
`high_leverage=True`). So **role-backend choice obeys the same capacity + learned weights as worker
selection**, and every role becomes a **new learnable surface**: `exp_abcd` / `feedback` can learn the
best backend *per role* the same way they learn the best implementer per task_type.

`route_as` is an **existing `ROUTE_TABLE` task_type used only as the routing prior**. Once a role has
accepted downstream outcomes, `route_role()` prefers learned weights for `role:<name>` and falls back to
`route_as` only while that role-specific surface is cold.

**That fallback never fired (found 2026-11-28).** The weekly relearn seeds a `role:<name>` row set from
the `route_as` priors, so every role bucket exists, and `route_role()` treated seeded priors as learned
weights: all five roles routed on their priors (0 observations each on 2026-11-28). For the
adjudicator that discarded real evidence: the closer and opener judges call `route_role("adjudicator")`
and record their offloads as `task_type='review'`, `review_outcomes.py` grades those runs, and relearn
folds the grades into `review` (codex n=433, gemini n=121, claude n=104 on a Brain copy). So
`ROLE_WEIGHTS_FROM_ROUTE_AS = {"adjudicator"}` reads `route_as` for that role. Every role pick now
carries `learned_bucket` and the chosen agent's `learned_n_obs`, and `router.route_decision_record`
keeps them on the run, so a judge pick drawn from graded weights is countable. The lanes hand that record to
`dispatcher.offload(route_decision=...)`, which stores it in the run's `routing_metadata` (added
2026-11-29: the lanes passed the keyword before `offload` took it, so from 2026-11-28 06:00Z every judge call
raised `TypeError`; the closer fell back to its Codex CLI judge, which records no run, and the opener judged
nothing. The lanes now pass it only when `offload` accepts it). The other four roles
keep their own bucket: their runs are not graded under `route_as`, and switching them would route,
for example, the prompt role on implement weights. That is a separate decision.

**A judge run no rule grades says so (2026-12-16).** Most lane-judge runs can never be graded: a
decision kind with no rule (closer `repair` / `evidence`, opener `park`), a `followup` the closer never
filed or routed to `[backlog]`, a `close` on a PR that closed unmerged, a park-triage call, or a run
that left no recorded decision (failed, unusable, superseded, not acted on). Since 2026-12-17 two of
these are graded where they make a checkable claim: a `repair` / `evidence` the lane closed the issue
on, and a park-triage close or `converge` revive (the owner's rules below). Every other park-triage
answer, such as a wait, an owner question, `not_met` or `cannot`, still has no rule. With no `outcomes` row
they read as waiting in every reader: 1,830 of feedback-store's 2,353 `open` runs. `review_outcomes.label`
now gives each one row in `feedback.NO_OUTCOME_RULE`, a class in the one learning-excluded set, so
`capability_effectiveness._classify` counts it `excluded`. The set is recomputed every pass and
replaces the rows (a rule or a wait that covers a run later clears its row, and a verdict is never
overwritten); a run with no recorded decision is taken only `DECISION_RECORD_WINDOW_SECONDS` (1 day)
after it ran. The review-outcomes row itself still counts these runs `ungraded`.

**Every seat, and no test (2026-12-16).** Three more kinds of judge run waited as `open` forever.
(1) The hosted seat's judge runs reach this Brain by design, through its replayed journal, under the
runner's home (`offload:/home/runner/.codex/orchestrator/<lane>/scratch`); the no-decision rule read
this machine's paths only, so 226 of them waited. It now reads every seat's paths
(`review_outcomes.seat_callers`). The value chain and the judge seats still read this machine's runs
only. Since 2026-12-17 a hosted pass's round records reach this machine too (lane-seat `lane_state.py`
`replay_hosted_rounds` appends them to `<lane state>/rounds-hosted.jsonl`, beside the lane's own
file, and `review_outcomes._round_items` reads both), so a hosted judge decision is recorded and
graded; before that a hosted opener's decision could never be.
(2) A session or test that redirected a lane's state (`CLOSER_CORE_STATE`) but not its Brain wrote
its judge runs into the live Brain: 25 runs, 13 of them in feedback-store's `open`. They get
`feedback.NON_PRODUCTION_RUN`, also in the learning-excluded set, and the lanes now keep new ones out
at the source (`closer_core.isolate_brain`: a run on a non-production state writes a Brain beside it).
Park triage run by hand in the production state, into a directory beside the seat's own
(`scratch/triage-dry`, `scratch/triage-manual-<n>`: 24 runs on 2026-11-11), is classed the same way,
since no lane writes those directories and `isolate_brain` cannot see them.

**Park triage is graded too (owner decision 2026-12-17).** closer-core's park triage and its two evidence
judges (the collector and the host runner) pick their agent from the graded review weights and gave none
back. `review_outcomes` now reads their round items (`park_triage_decisions`). It grades a closing claim
(`obsolete`, or the collector's or host runner's `all_met`) by a reopen, the rule an opener `done` has. It
grades a `converge` revive by the issue's delivery after it, the rule a filed follow-up has. Every other answer
(waits, owner questions, `not_met`, `cannot`, unreadable answers) is NO_OUTCOME_RULE with its reason. The lane
now names each item's run (`run_id`). These are new rules inside an existing feedback surface, so the SVG is
unchanged.
(3) A `close` or `start` on a PR no tracked run made (a Renovate PR: Deliverable-Render#195, 12
decisions) can never be graded, since the sweep judges a merge on the PR's run rows; after the
decision window it is `NO_OUTCOME_RULE`, `no_tracked_run`, cleared if a run row appears. No stage,
component, rail/role classification or feedback surface moved; `orchestrator-loop.svg` is unchanged.

**Judge seats (owner, 2026-11-28).** Two seats on the adjudicator are now set by the graded
lane-judge record (`review_outcomes.judge_seats`, one 90-day `JUDGE_WINDOW_DAYS` window for every
bar, read-only, cached 5 minutes):
- **Cursor joined the role on probation.** `cursor_seat` makes it `last_choice` when, over at
  least 10 runs, fewer than half its answers are usable, or when, over at least 10 graded with
  at least 3 FAILs, its FAIL rate is at least 3x the peers' (gemini, codex, claude) pooled rate. It
  is `removed` when, over at least 20 graded, its FAIL rate is at least max(25%, 4x peers). A
  last-choice seat is tried only after every other candidate, so its record keeps accruing; a
  removed seat drains as its FAILs age out of the window (the line prints the first date).
- **Muse earns a review rung.** `muse_ladder.decision("review")` lifts it from a late review seat
  once it has 5 graded at 80% PASS (`muse_seat`). Until then `route_role(..., low_stakes=True)`, which
  the opener's ordinary judge passes, sends the call to muse first while muse has fewer than 7
  judge runs this week. Strong calls and the closer's calls never take the floor; a shed muse
  never blocks one.
- Picks carry `seat_policy` (`muse_review_floor`, `cursor_last_choice`) in `route_decision`.
  `review_outcomes.py run` and `probe` print one `judge seats` line every tick: cursor's state,
  runs, usable, graded against 20, FAIL rate against peers, and muse's rung, graded against 5 and
  week's floor. An unreadable Brain leaves cursor eligible and muse late with no floor.

| role | replaces / upgrades | judgment it adds | status |
|---|---|---|---|
| **RedirectAgent** | `redirect_policy` heuristics | read log+diff+AC → action + corrected prompt | **retired 2026-11-28** (sweep role calls and apply off; the watch sweep stays) |
| **PromptAgent** | dispatcher generic templates | issue → dispatch prompt or issue body; batch routes once, per-item scored runs | **retired 2026-11-28** (replay 8/31 vs bar 22/31; dispatch seam selects nothing, advisor never offers it; batch CLI kept for hand use) |
| **DecomposerAgent** | `epic_lane` planner prompts | vague/large goal → subtask DAG | **retired 2026-11-28** (dispatch seam and redirect `decompose` no longer call it) |
| **TriageAgent** | `backlog` worth-it filter | which items now, skip underspecified, batch | **built, shadow (2026-06-20); optional fresh ranking consumption behind `ORCH_TRIAGE_CONSUME` (default off)** |
| **AdjudicatorAgent** | `runtime_ac_panel` / `adversarial` dispute step | verify a lone reviewer veto vs. ground truth | **built, shadow (2026-06-20)** |

PromptAgent was offered at the `research-program` and `repo-audit:phase-4` batch-filing
surfaces until its retirement on 2026-11-28; the bindings stay as history, and the advisor names the
retired row as not live instead of offering it. `run_prompt_batch` consumes one per-cycle prompt-role decision for a whole
batch; each body retains its own validated role run and outcome lineage. Explicit
batch authoring does not enable automatic dispatch roles: an unset `ORCH_ROLE_SHADOW`
still leaves that seam off, and the delegate CLI reports the unset gate once.
Single-body, one-prompt, and no-batch declines are `wrong_moment`, so they remain
visible in surface counts without demoting the binding or rewriting past events.

The weekly `switch_review` also consumes `value_chain_monitor`, a deterministic
read-only rail beside Monitor and verify. It compares independent situation populations
with ledger invocations and existing Brain influence edges, naming the earliest broken
step and input switches held off. Unknown demand never becomes zero. It changes no
selection, gate, dispatcher or lifecycle decision; the existing weekly artifact carries
the section rather than a second audit log or inventory.

**The section checks its own rows (the measurement-integrity program, 2026-12-21, owner decisions
F1, F2, F5).** On 2026-12-21 a reconstruction of all 52 rows from each capability's own records
agreed with the printed row on 11. The section now opens with one header line,
`integrity: X inconsistent, Y unverifiable, Z unclassified (of N rows; K consistent); blocking B,
drainable D`, and each row carries three fields:
- `invocation_source`: `own_record` when a reader of the capability's own record replaced the
  ledger's generic heartbeat count (Brain panel runs, influence edges, run tables, experiment
  folders), `ledger` otherwise. The generic count stays beside the replaced column, never counted.
- `integrity` (`integrity_of`): `inconsistent` when a step is above its upstream step or a second
  reader of the same population disagrees (`primary_count`, e.g. adversarial-review's panel
  artifacts printed beside its panel runs); `unverifiable` when invocation is the generic count;
  `consistent` otherwise.
- `coverage_basis`: `since_live` when demand counts only situations after the mechanism went live
  (`surface_live`, with the earlier ones printed beside demand as never offerable: the stall hooks'
  312 stalls before 2026-12-07, adversarial-review's 1,392 merges before its 2026-12-06 trigger),
  `window` when the row existed for the whole window, none otherwise.
A row that would grade `works` grades **`under_reached`** (ranked after `no_success`) when all three
allow the comparison, demand is at least 20, and fewer than half of its situations were invoked.
Test-written ledger events (`is_test_marked`) are dropped by one view (`production_ledger`) that every
ledger reader in the monitor uses, and their count prints beside the row; the ledger on disk is
unchanged. The improvement check (`capability_improvement`) asks about the lowest conversion first and
never asks the owner about an `inconsistent` row; that row's reader goes to an agent issue instead
(below, `instrument_findings`, instrument `value-chain-monitor`). `blocking` is the inconsistent rows
and `drainable` is the same rows, because every one is filed (owner decision 2026-12-22; until then
only the rows an improvement question was waiting on were, and 9 of 12 had no drain).

The same weekly report's `stuck_lane_targets` section reads the last 200 lines of
the opener-core and closer-core round journals under `ORCH_STATE_DIR` (default
`~/.codex/orchestrator`). Each target's newest consecutive run of identical action
and reason/error text is SUSPECT after at least six rounds spanning one hour.
Explicit parked, complete and `held:` skip decisions, the opener's `already-pr_linked`
and park-triage probes are excluded and counted apart; a target judged six rounds running
with no effect action is also SUSPECT (2026-12-05). The report names
every suspect, prints measured round counts when drained, and preserves
unreadable or malformed journals as unknown. It is FYI only and changes no lane state.

**Its `outcome` step reads what became of a run from `outcomes`, and counts it with the one
classifier of these edges (2026-10-11).** It counted an acted-on edge's own `outcome_verdict` and
`durability`, the copy that `capability_effectiveness` stopped trusting the same day (see the
feedback loop below), against a private verdict-and-durability set, and never read `failure_class`.
`_brain` now replaces the edge's copied columns with its target's `outcomes` row, read when the
report is made, and adds the target's `runs.role_name`. Each acted-on edge is then classified by
`capability_effectiveness._classify`, which applies `feedback`'s predicates
(`LEARNING_EXCLUDED_FAILURE_CLASSES`, `role_target_kind`, `outcome_is_terminal`). So the monitor is
the third reader that agrees with the lifecycle on what an outcome says, and it has no predicate of
its own. Only a terminal outcome, good or bad, is the `outcome` step. Every other class is counted
in its own field and printed beside it with a legend:
- `excl`: learning-excluded;
- `assoc`: an edge onto a role run, whose outcome is a copy of the acting run's (set aside at
  `acted_on` since 2026-10-12, below);
- `sweep`: a merge the durability sweep has not judged;
- `nomerge` (`unres` until 2026-10-12): a run that never merges. Since the owner's decision that
  day, it is set aside here and scored by verdict in `capability_effectiveness`, so the FAIL
  among them no longer counts at this step (agy-runtime-isolation's 8);
- `open`: no outcome yet.

`no_outcome` now means something can still resolve, which is only `open` or `sweep`. When every
evidence edge is excluded, the first break is `outcome_excluded`. When nothing can ever be scored,
it is `outcome_unscoreable`. This is the split `capability_effectiveness` reports as
`excluded_only` and `unscoreable`. An unread Brain still leaves every count unmeasured.

Measured on a copy of the live Brain, with the same inputs and clock on both sides:
- role-triage's `outcome` fell from 2 to 0 (12 excluded, 281 associations), and its first break
  from `works` to `outcome_excluded`. Its two outcomes were edges still reading PASS/durable on
  Trend_Model_Project#5913 and #5944, whose outcomes the 2026-10-04 relabels had cleared to
  `unattributed_delegation`. They had been the report's only `works`.
- offload moved from 48 to 46 (15 excluded, 1,742 associations).
- deliberate-break-verifier moved from 64 to 106 (5 awaiting the sweep). The 42 new ones are merges
  the fleet verifier marked `NON_PASS` while their durability is pending, which
  `outcome_is_terminal` treats as final.
- agy-runtime-isolation moved from 4 to 12: 8 FAILs, plus 11 excluded and 38 unresolvable set aside.
- role-adjudicator, runtime-ac-checks and testgen-lane each moved from 0 to 1, a `NON_PASS` merge.
- role-redirect's 762, role-prompt's 8 and role-decomposer's 4 acted-on edges are all associations.

The other 37 rows are identical. No first break other than role-triage's changed. No stage,
component or surface moved, so the loop diagram is unchanged.

**The section reaches a reader, `works` needs a success, and a role run is not acted on
(2026-10-12, owner decisions).** Three changes followed:
- **The tick writes the readable report.** The tick ran `switch_review.py --json` alone, so
  `format_report`, the monitor's declared consumer, never ran in production. The `value_chain` key
  reached `switch-review.json`, where nothing reads it, and no owner question was ever raised from
  switch review. The tick now also passes `--text-out`, writing `$ORCH_STATE_DIR/switch-review.md`
  beside the JSON, in one step that is whole or fails the step loudly. CLAUDE.md §6 and the
  repo-audit and rail-exercise skills name that file as the measurement a capability verdict cites.
- **`works` needs a durable success.** A terminal outcome is not yet value. `outcome_success` counts
  the terminal outcomes that are a durable success (`feedback.outcome_is_durable_success`, the
  lifecycle's predicate), and the chain breaks at `no_success` when outcomes exist and none
  succeeded. role-adjudicator, runtime-ac-checks and testgen-lane each held one terminal outcome
  and no success.
- **A role run is not acted on.** An edge onto a role run is counted in `acted_on_associations`
  beside `acted_on`, not in it, because the run that took the role's advice carries the
  capability's own edge. On the same copy, offload's `acted_on` falls from 1,803 to 61,
  role-triage's from 293 to 12, role-adjudicator's from 40 to 1, and role-redirect's from 762 to
  0. That last is the defect #540 named: nothing records which run acted on a redirect proposal.

No first break changes on today's data: every row these touch breaks earlier or has unmeasured
demand. No stage, component or surface moved, so the loop diagram is unchanged.

`windowed-capacity-policy` is measured where it is used (2026-12-22, owner decision): one situation is
one agent choice in opener-core's round journal (`start`, `retry-start` or `no-capacity`). Its former source, the
relay's pacing log, stopped with the relay, so the row had been judging a frozen 548 decisions while
the opener made 988 (120 of them retries). Acted on is each start; the outcome is closer-core's
closure of the issue, credited to its last start (a replaced start is `no_merge`), which
is the issue's delivery and never proof that the capacity reading was the best one. An unread journal
is unmeasured. See `docs/capacity-pacing.md`. This adds no dispatch, store or row; the loop diagram's
relay edge into this row is replaced by the opener's choices.


**An experiment member run has no outcome path (2026-10-12, owner decision "trace and wire
winner").** `exp_abcd` records each member run with the `abcd-experiment` capability and never
writes its `outcomes` row, by design: a member commits on an isolated branch, never pushes, and is
judged in `evaluations_v2`. A winner reaches delivery only through `synthesis_promotion`, whose
outcome lands on the SYNTHESIS run. The trace, on a copy of the live Brain and the live mirror's
`experiments/`: 257 promotions; 254 expired in `evaluated` before any synthesis (about 24
experiments a day against a ship gate that launches one a day); 2 synthesized no commit; 1
(strategy434) reached `candidate_ready`; 0 were linked to a delivery, because `link-delivery` is a
CLI with no production caller. Over REST, no `exp/*` branch was ever a PR in the seven repos the
experiments ran on. So abcd-experiment's 12 edges read as "awaiting outcomes" for a wait nothing
could end. `feedback.experiment_member_target` names a member run (identity v2 with a member id,
and not a synthesis run). `capability_effectiveness` counts such an edge as `no_outcome_path`,
never scored, even when another writer put an outcome on it: that is not the arm's delivery. The
value-chain monitor sets it aside at `acted_on`, as it does an association. On the same copy,
abcd-experiment moves from `not_yet_measurable` to `unscoreable`, and its `acted_on` from 12 to 0.
Every other row is identical. No stage, component or surface moved, so the loop diagram is
unchanged.

**A verified winner can now be delivered and scored (2026-10-12, owner decisions).** Two of the
three breaks above are closed. `exp_abcd.followup` passes `default_delivery_discovery` to every
reconcile, so a `candidate_ready` promotion links itself when exactly one PR in its repo names the
candidate id in its body and the keepalive ingester has recorded exactly one run for that PR, the
row `default_outcome_lookup` reads. No PR, two PRs, an unrecorded PR or an unreadable GitHub link
nothing and are reported as `delivery_discovery:<status>`. The candidate body now tells its
deliverer to name the id. The root synthesis run, where `default_mirror_outcome` lands the
delivery, carries the `abcd-experiment` edge; a resume run does not, because it is not the outcome
anchor and an edge there would wait forever. Nothing here opens a PR: publication stays with the
repository's issue/PR workflow. The first real trial is strategy434, delivered to PAEM#2336. The
remaining break, intake, is unchanged. No stage, component or surface moved, so the loop diagram
is unchanged.

**The research lane has its own input (2026-10-12, owner decision: build intake, keep launching
off).** Its only input was `backlog.json`, written by dispatch discovery, which retired with the
dispatch lane: the file was last written 2026-09-17 with 0 issues, and every tick printed
`no_subject`. `backlog.py --research` now writes `research-backlog.json` each tick (orchestrate.sh,
skipped when gh is deferred): open issues that are prioritised or ready, minus trackers, automated
and sync issues, paused or in-progress ones, epic/cross-repo/mechanical ones, anything with an
open PR, and anything `dispatcher._remote_skip_reason` refuses (`agents:paused`, any `agent:*`
writer), with a count per reason; a repo it cannot read is named, never read as empty. One exception (2026-11-11, owner decision): an issue closer-core's park triage labelled `experiment:candidate` (agents tried it and did not converge) is eligible despite its `agents:paused`; the pause keeps the opener from repeating the same attempt, and a comparative experiment is the changed attempt. Any `agent:*` writer or lock still refuses it. The tick
plans research from it only while it is under two hours old, and the TICK-PLAN line prints the
research status beside its inputs and skip reasons. At launch the issue is re-read and refused if it
is no longer open or has since been paused or given a writer, and the subject cooldown is per issue whatever arm set is proposed (Workflows#2710 was
launched 123 times because a new arm mix passed it). Live read after review: 7 eligible of 72 open
issues in 16 repos, 6 of them owned or paused; a shadow tick planned 1. The 2026-10-17 owner decision supersedes that launch hold: the bounded producer below now supplies `tick:experiments`, independently of dispatch.

**Comparative experiment producer (2026-10-17, #677).** This extends the existing
research scheduler, ABCD members/evaluations, subject cooldown and claims, and delivery
rails; it is not another research program or capability registry. `experiment_producer`
draws hourly with `p = 1 - exp(-λ Δt)`, default λ=2/day, hard cap 4 per UTC day.
`experiment-producer.json` in `$ORCH_STATE_DIR` persists every draw under a lock;
a firing draw reserves a daily slot even if subsequent admission/launch fails, so failures
cannot exceed the cap. Capacity skips consume their draw time rather than accumulating
future launches. The diagnostic names blocking pools and coverage debt beside drainable cells.

**Opener intake reservation (2026-11-11, owner decision).** The producer's subjects had to be open, unowned issues at the hourly tick when its draw fired, but opener-core starts most new issues within about an hour of filing, so trial 1 launched 4 of a designed ~42 and trial 2 launched 0 with 20 `no_subject` ticks. opener-core now calls `experiment_producer.reservation_offer` before it starts an issue. The producer takes one at the design rate (a token bucket at `ORCH_EXPERIMENT_RATE_PER_DAY`, at most `DAILY_CAP` banked), only when the issue has acceptance criteria and at least two seats pace `ok`, and records it. The opener labels it `experiment:reserved` and holds it for `RESERVE_HOLD_SECONDS` (3 h). The research feed accepts it as an ordinary subject, `choose_subject` prefers it, and its launch skips the Bernoulli draw because the token was the draw (pacing and the daily cap still apply). A reservation not launched in time is released by the opener, which then starts the issue normally, so the hold always drains. This is a rail change to the producer's intake only: selection stays deterministic and the router is untouched.

**Opener triage wait (2026-12-10).** role-triage's per-issue verdict reaches a start only if the role judged the issue before the opener started it, and the hourly cycle could not: 36 of 54 first local starts in two days had no verdict, 34 of them younger than an hour and 25 first listed by the opener in the round that started them. opener-core (config `triage_wait`) now holds a non-retry local start with no verdict for ONE round, as a `ready` row marked `triage_wait`, and starts it the next round whatever the verdict says, so the hold drains itself. The round that holds it fires `triage_shadow.py --pending <targets>` once, detached: the same role call as the hourly cycle over the held targets only, whose rows carry `pass: opener-wait` and are verdicts, not an ordering snapshot (no rule pick, no ranking, outside `summary()`). The opener never waits on the model. The role, its registry entry and the router are unchanged; this is a second caller of an existing role. Measure: `triage-verdict-reach.py --since <deploy>`, at least 80% of first local starts with a verdict once 20 have started. Kill switches: the opener's `triage_wait: false`, or `ORCH_TRIAGE_SHADOW=0` (the hold then still expires after one round).

**Range-lane population from opener-core (2026-12-06, owner decision; the daily slot was retired 2026-12-23).** Fleet range work reaches
`backlog.json` almost never (a live preview that day found 3 backlog items, all implement/closer)
because it flows through opener-core, whose judge types every issue it starts
(`implement | mechanical | testgen`). `range_lane_rollout` therefore reads the opener's target
records (`$OPENER_CORE_STATE`, else `$ORCH_STATE_DIR/opener-core/targets`, read-only) beside the
backlog and counts the range-typed records of the last 30 days as its situation population. The
double-dispatch rule: the lane takes only a record the opener judged startable and has NOT started
(`state == "ready"`, younger than the opener's 24 h `FRESH_LOCK`, the issue open and unheld, read
live), and takes it through `router.plan`, whose atomic per-target claim opener-core honours
(`blocked_reason` "live claim by"); once the lane's agent opens a PR the opener records it
`pr_linked` and the closer owns it. Every other opener record, and a backlog item the opener holds
in a started state, is opener-owned and reported, never dispatched. The opener's own local starts
already receive the range capabilities through the `opener:start` lane hook (testgen-lane,
codemod-campaign, cross-repo-coordination; epic-decomposition until 2026-12-23), so the lane does not re-offer them
there. An opener journal older than 2 h or unreadable is a named block (counts `None`, never 0),
and the preview prints `opener_range_population`, `opener_owned` and `drainable` together. On the
day it shipped those read 17, 17 and 0: the opener started every range record itself, so the lane's
drainable set is the overflow the opener judges but cannot start (a full cap), which was empty. The
flag defaults on in `orchestrate.sh`; the July trial window that reverted it is removed. This is a
new read edge into an existing rail; selection stays with the router.

**Codemod-campaign paired trial (2026-12-09, owner decision).** The owner's words: "Build a campaign
detector; on the next fleet campaign, turn the range lane on for a random half of the repos only, with
the usual route on the other half. Compare hours to close, rounds and repairs. Undo: flag off."
`campaign_trial.py` is a rail (no model call). A FLEET CAMPAIGN is one title, normalised (case and
leading bracket tags only), filed in at least three fleet repos (`backlog.SUPPORTED_REPOS`) within 72 h
of the first; one issue per repo; a non-fleet repo is counted beside it, never in it. Autopilot
coverage rounds (`autopilot round N`), `perf(ci)` tasks and bot-filed series are excluded by name
(`EXCLUDED_SERIES`). On the 90-day history to 2026-12-09 (1,661 issues) it finds five groups, every one
a campaign on reading (py-floor 17, CI-3.12 15 plus Collab-Admin, the #435 gitignore campaign 6, the
fork-Gate fix 3 + 8 split by title variants): 0 false positives; on the last 54 days, the two.

*Where it runs, and the race.* The opener starts a new issue a median ~14 min after filing, so the
hourly tick or the daily range slot would arrive after it. The detector therefore runs inside the
opener-core round (`opener_core.campaign_trial_screen`, behind its `config.json` `campaign_trial`),
after `read_demand()` and before the first `handle()`, over the opener's own candidates. It records
each member once (Brain `campaign_trial_members`, INSERT OR IGNORE; seeded split, range gets floor(n/2),
a late repo goes to the smaller arm), claims every live range member as `campaign-trial` with a
pid-less claim, and runs the range lane for them synchronously (`dispatch_range`: release the lease,
`range_lane_rollout.build_rollout` with the router's per-target claim, the range lane's linked-PR
check, `dispatcher.run`). A target that does not launch (the plan raised, the rollout was ineligible,
the guard or dispatcher skipped it, or its launch raised before a child was stamped) gives back the
claim the router took for it in that process (`claims.release_unlaunched`: only a claim whose one
stamped pid is this process), so the screen can re-lease it. The dispatcher hands the worker a
launch guard (`claims.launch_guard`, an inherited lock) that keeps the claim held if stamping the
worker's pid fails; a successful stamp removes it, so after that the pid, the TTL and `reap_stale`
decide alone (a detached descendant of a killed run would otherwise hold the target indefinitely). Until 2026-12-13 that claim outlived the
dispatch child: the trial could not re-lease it, and the opener read its dead pid as free and started
the issue. Same process, same order: the opener's own `blocked_reason` reads "live claim by
campaign-trial" or the agent's claim. An issue the opener started before the campaign reached
three repos is in neither arm (`pre_started`). The trial does not read `ORCH_RANGE_LANE_ROLLOUT`.

*Latched-gate answers.* The claim: drained by claims' own TTL (`CLAIM_TTL_DEFAULT`, 30 min) on a
pid-less meta, evaluated by every reader, so it lapses with no process running; renewed only by a
screen with the trial on; the opener reads it through the same constant; every screen prints
`leases L, stall-due S, released R, ..., lease lost K` and records its pass in Brain
`campaign_trial_screens`. `lease lost` counts range members whose claim the trial could not take
(another agent's claim dir, which `claim` never takes over): each is one the opener may start. Dispatch
attempts count every outcome (`dispatched`, `dispatch_failed`, `dispatch_blocked`) toward
`MAX_DISPATCH_ATTEMPTS` (2); once all attempts fail or block with zero launches, the screen releases
the lease immediately (`released`, `"dispatch_exhausted"`) instead of retrying or stalling 48 h. The
stall: 48 h after assignment with the issue still an opener candidate (no PR), the screen releases it
and records `range_stalled`; it runs every round whatever the lease state. The kill switch:
`ORCH_CAMPAIGN_TRIAL=0` or `$ORCH_STATE_DIR/campaign-trial/off` releases every lease at the next
screen (`trial_disabled`); with no screen they lapse within 30 min. All three fail toward motion: the
opener takes the issue.

*The read.* `campaign_trial.py read` per member: hours filed to closed, agent rounds (Brain runs on
the issue and its linked PRs), repair issues citing it, closed-unmerged PRs; per arm the median hours,
rounds per issue, repairs, and for the range arm dispatch health (`dispatched`, `never_dispatched`,
`stalled`, `released`, `dispatch_failed`, `dispatch_blocked`, `dispatched_median_hours_to_close`) so
dispatch failures are never misread as range-lane performance. Unreadable fields are None, never 0.
Complete when every member closed or 30 days after filing; stop rule 2027-03-31 ("no campaign
arrived"). The value-chain monitor's codemod-campaign row measures demand from `inputs["fleet_issues"]`
(independent of `screen()`), counting only issues filed since `TRIAL_START_TS` through the screen's own
boundary (`campaign_trial.split_at_trial_start`); campaigns filed before the surface existed print beside
the demand as `+N filed before its surface went live`, never as a `not_offered` wiring break (2026-12-10:
the row read demand 5 / not_offered while all five predated the detector). Offered comes from campaigns detected, invocations from campaigns dispatched,
and prints `blocker no_screen` when enabled `screen_runs` is 0; `lane_hooks.OWN_SITUATION` reads the
arms and distinguishes `no_screen` (detector uncalled) from `no_campaign` (detector ran and saw none).
The loop diagram records the connection.

Released unowned feed issues retain the existing claim, fresh subject read, production
reservation and per-issue cooldown gates. With probability 0.5 the oldest forum item
(`experiment:forum` or at least nine checkboxes) wins; otherwise cells older than 21 days
come first, then age-weighted task classes and uniformly selected subjects. Arms are the
incumbent in learned rank order and the stalest challenger; 25% add a distinct member/arm
with the incumbent agent and a test-first brief. Every arm's seat must be arm-eligible
(`experiment_producer.arm_pacing`): pacing `ok`, or held back only by a projection (the #668
pacing model's warn/shed, or gemini's local weekly soft budget). A real cutoff (an active,
manual or unreadable 429/cooldown marker, failed auth, an unresolvable model, or a non-ok
state with no projection behind it) keeps the seat out (owner, 2026-11-11). Of the router's
backup seats only those in `EXPERIMENT_BACKUP_ARMS` may field an arm; the router has no backup
seats since 2026-11-11 (aider removed, muse a routine late seat), so that exemption is currently a no-op. Only comparative evaluation evidence refreshes route-table coverage; ordinary merges
do not. Model-version canaries remain follow-up work.

**Strategy (pair) arm (2026-12-06, owner decision).** `strategy-experiments` had one supervised run
(strategy434-20261006: pair 5.33 vs single 4.00 over 3+3 arms) and no automatic caller, because the
tick plans from the producer and only `research_scheduler` read its switch. The producer now fields
the existing `pair` strategy itself: on every implement subject (`STRATEGY_PAIR_SHARE`, 1.0 since
2026-12-23, half before; a hash of the target, so no rng is consumed and a re-plan agrees), `strategy_pair_arm` adds one arm
whose implementer is the incumbent and whose reviewer is the challenger, so it compares against
single(incumbent) with the implementer held fixed and takes no extra neutral-judge seat. A pair that
does not fit the spare seats is dropped and never blocks the singles. `ORCH_STRATEGY_EXPERIMENT`
defaults ON in `orchestrate.sh`; `=0` turns it off. The value chain reuses the producer's outcome
path: invocation is the launch (`tick._record_producer_strategy`, which also writes `strategy.json`);
`exp_abcd.producer_followup` launches the reviewer after the implementer completes
(`launch_pending_reviews`, which only the research branch called), and a failed review drops the
pair's candidate while the singles are judged; usable is the pair's candidate scored by every
neutral judge (a `success` heartbeat, plus the `strategy_experiment.write_evaluation_result`
receipt switch review prints); acted on is that candidate delivered, when
`_mirror_producer_delivery` adds an accepted `strategy-experiments` edge onto the same delivery
run, whose judged outcome is the row's outcome. The monitor's situation count is producer launches
on implement subjects. Pass number: the `strategy-experiments` row's `acted on` printed by
`value_chain_monitor` is at least 1 once the first producer experiment with a pair arm has a
terminal `producer-delivery.json`.
**The pair test (owner decision 2026-12-23).** `strategy_experiment.pair_test` counts fair pairs
reviewed under the current instructions (`exp_abcd.PAIR_REVIEW_INSTRUCTIONS`, stamped on each review seed;
version 2, 2026-12-23, asks for every real defect to be fixed, and the count restarted there): the pair must score strictly above the BEST single arm of its own
experiment. 11 wins within 20 fair pairs keeps the row and the 10th non-win retires it; the renewal probe
`strategy_comparison` settles on that tally, and the producer stops fielding pairs (`test_lost`) on the
same one. Cost is reported and never decides, because no pair arm has ever had a whole-run cost.

The frozen issue body and its hash are written before member launch. Missing or changed
specifications cannot be recovered for paid evaluation. Members inherit git's
`remote.origin.pushurl=file:///dev/null/orch-no-push` via `GIT_CONFIG_*`; after collection,
remote `exp/<id>-*` refs must be absent. A pushed member stops with `member_pushed`.
Two anonymized judges excluded from the participating agents score exact member identities;
named-test `local_verify` is required for delivery. Only a locally passing winner's exact
commit is pushed, as `orch/exp-<id>`, without synthesis. If no arm passes, the experiment
ends `no_winner`. A fresh issue and complete open-PR body read refuses collisions before
push; GitHub failures leave a retryable receipt and let unrelated cadence continue.
The verified member enters the existing canonical `candidate_ready` phase through a producer-only edge, preserving exact member lineage without fabricating a synthesis run. Subsequent followup reuses `default_delivery_discovery` and the existing delivery/outcome reconciliation.
**How a producer winner's outcome reaches the capability (2026-12-06).** Three breaks kept the second trial's 7 merged, durable winner PRs at `abcd-experiment` outcome 0, and are closed together. (1) The link reads the producer receipt's own PR number (`synthesis_promotion.delivery_record`, the keepalive run for that PR); body-marker search is only the fallback, because an agent that rewrote a winner's body (Orchestrator#1498) unlinked it and the candidate was retired as stale after its PR had merged. (2) A producer winner has no synthesis run, so `default_mirror_outcome` records one accepted `abcd-experiment` capability edge onto the delivery PR's keepalive run (`_mirror_producer_delivery`, one edge per delivery, no outcome written: the run's own judged outcome propagates over it). (3) `exp_abcd.producer_followup` keeps reconciling a `merged` receipt until the promotion is terminal; `merged` is terminal for the producer's lock, never for `merged -> durable`, and the early return had left 6 promotions at `canary` with durability `pending` while the Brain had judged them durable. Pass number: `value_chain_monitor` prints `abcd-experiment` outcome equal to the number of producer winner PRs whose promotion crossed `merged` after this change's mirror deploy, read once each has a durability verdict.
The PR names the candidate ID and `Closes owner/repo#N`, and carries a keepalive-capable
winner label or `agent:codex`. It is **ready for review**, following the repository readiness
invariant that supersedes #677's original draft wording. The subject's `status:in-progress`
is removed on no winner, discard or 72 hours without a PR; failed label mutations retry.

`orchestrate.sh` has one independent export block: producer defaults ON, research and
dispatch retain their existing OFF defaults. First deployment persists a UTC trial end
21 days later. The default stays ON through the seven-day winner merge grace and while
merge states remain unknown; only a persisted `fail` self-expires it. From the window's end,
`experiment_producer.py --trial-verdict` polls at most once per UTC day until it persists
an immutable `pass` or `fail`. Passing requires six winner PRs from the trial's launch
cohort merged by the grace deadline; a pass is persisted at the first poll that counts six
(merges only add), and a fail only after the grace (2026-12-06: the first poll used to wait for
the grace, so trial 2 held launches from 12-01 with 7 winners already merged). Unknown merge states record their count and stay
`pending` for a later daily retry. Explicit environment overrides remain available.
The launch switch only stops new experiments: existing producer experiments retain
collect, judge, delivery, reconciliation and lock-release followup for 30 days, subject
to the existing frozen-spec, budget, panel and 72-hour no-PR lock limits.
`switch_review.py --text-out` always prints launched, evaluated (at least two scored arms),
winner PRs, merged winners, fresh/total cells, and skip counts/reasons, including zeros.
A local green gate proves this wiring; it does not prove deployment or a passed live trial.


`issue_size_quality` extended that weekly caller until 2026-11-28, when it was removed with the
DecomposerAgent it existed to decide (the module still runs by hand). It was a read-only join: every closed issue in
the 90-day reviewed-fleet population contributes its checkbox-count band, and only PRs merged
by the issue's close can contribute canonical Brain outcomes. PASS uses the final adjudication;
verifier NON_PASS preserves the original verifier judgment. Fleet facts supply merge time for
the existing seven-day durability window; the broke-later column uses fleet-shapes' bad-durability
definition. Every rate carries its sample count; an answered zero is zero, and an absent sample
is unmeasured. Per-repo search pagination and errors remain explicit. The existing weekly command
writes `$ORCH_STATE_DIR/capability-program/size-quality.json`, with one observation per week.
After complete observations span two weeks, compare 16+ tasks to 1–4: at least ten percentage
points of degradation names `file_opener_bucket_wiring_issue`; otherwise it names
`retire_issue_level_claim`. These are evidence dispositions of the issue-level wiring claim,
not lifecycle changes or a new owner approval queue. Partial or stale observations cannot decide.

Until 2026-11-28 a redirect `decompose` verdict called the router-chosen shadow DecomposerAgent and
attached its plan only after the existing epic validator accepted it; since the role's retirement it
keeps the deterministic 2–3-slice prompt and names the retirement as its reason. `ORCH_ROLE_SHADOW` and the
existing per-cycle cap still govern model transport. No valid plan leaves the deterministic
2–3-slice prompt with a concrete fallback reason. The plan retains the role-run id when present;
this seam never dispatches subtasks or changes live-apply authorization.
The same weekly artifact reports adversarial high-stakes demand from `fleet_shapes`' exact
merged-agent population: workflow/metadata and auth/data paths, or the single 500-line
size threshold, beside the independent label count. Raw paths are counted before top-three
shape grouping, so a small auth change cannot vanish behind docs/tests/scripts. Missing
facts stay unmeasured; measured zero is printed as zero. The production weekly caller
records one match observation per UTC week in the existing capability ledger, never a
review invocation or usefulness verdict.

**The shape rule is live (2026-12-06).** It waited behind a shadow gate in the advisor's probe:
two complete weekly observations, i.e. weeks with no PR facts missing. Every week has some
(64 of 2,094 on 2026-12-06), so the gate could never open (a latched gate), and the merge's own
trigger read labels and titles only: 6 of 2,094 merged agent PRs in 60 days against 1,137 by shape.
Now `merge_guard.pr_metadata` reads the PR's files and line counts, and
`adversarial.shape_reason_at_merge` adds the shape rule after the label and title routes, so a
high-stakes shape gets the post-merge panel; the probe no longer consults the shadow gate (the
weekly observation is still recorded and reported). Kill switch:
`ORCH_ADVERSARIAL_SHAPE_TRIGGER=0`. Expected volume is about 19 panels a day, one router-chosen
reviewer each, detached after the merge and never blocking it. Usefulness is the panel's own value
chain (a BLOCKED verdict's follow-up closed met is a real defect); the 2026-10 retrospective found
6 of 16 BLOCKED PRs later broken or repaired against 1 of 14 PASS.


**The panel follows the population, not the merge path (2026-12-22).** A panel ran only where the
merging code asked for one. Of 160 high-stakes merges since the shape rule went live, 58 of the 84
outside the closer lane had one and 1 of the closer's 76: closer-core passes
`skip_immediate_advisory=True`, which also stops the post-merge spawn. `adversarial_sweep.py` now runs
each hour in the active tick. It lists the fleet's merges from GitHub, adds to `fleet_shapes`' facts
the ones that cache does not hold (it followed the Brain's keepalive rows, 444 of 733 merges, so the
true demand was 183), and starts one detached panel for the newest high-stakes merge without a
conclusive verdict. The monitor's demand and the sweep's backlog are one function
(`value_chain_monitor.adversarial_live_merges`). Its line prints unreviewed and drainable together; a
merge that three panels could not judge is named as given up. Its follow-ups leave the source issue to
the lane that merged. `merge_guard` still starts its own panel at once for the callers that ask. Kill
switch: `ORCH_DISABLE_STEPS=adversarial-sweep`. (A trigger of the existing panel; the diagram's panel
box is unchanged apart from its description.)


## The feedback loop closes over both surfaces

The **feature goals ledger** (`feature_goals.py`, U-GOALS) extends these feedback
surfaces with owner-stated goals, named read-only measures, dated evidence and
append-only history at `$ORCH_STATE_DIR/feature-goals-history.jsonl`. Dedup checked
value-chain, firing-regression and capability-target readers: they measure wiring,
not owner goals. The weekly switch review always prints goal / measure / last value /
drift, including the drained count. The daily `feature-goals` cadence independently
checks `GOAL_SILENCE_DAYS` of observed silence or wrong-direction evidence and
creates or updates one labelled drift issue per feature; measured recovery closes
that issue. Unknown remains `unmeasured — would need <query>`, distinct from zero.
The promotion measure imports the existing switch-review reader. Since 2026-10-18 every
goal has a live source (#756 and this change): comparative reads #676's shadow report
(measured only when `optimal`), random retest reads the producer's route cells, the three
pacing goals read `capacity.pacing_report()` (the #668 pass numbers as data, computed by the
same `pacing_usage.final_usage`/`period_results` helpers the text `pacing-report` renders,
read-only), and keepalive acceptance reads the `Deterministic gates: P/T passed` line that
Workflows#3985 writes into merged keepalive PR bodies, counted from the gate's deploy
(`KEEPALIVE_GATE_LIVE`). Each passes its source's own unmeasured reason through.
The first observation establishes history unless a measured source proves a complete
retrospective silence window or dates the last successful promotion; a declaration
date never fabricates fourteen days of evidence. This feedback rail changes no dispatch, approval or capability
gate. `ORCH_DISABLE_STEPS=feature-goals` disables its daily caller; rollback removes
that caller and the weekly report seam. The external Sunday task remains a separate
consumer: its coordinating session quotes the section verbatim into #575 with
`goal-drift issues open: N`, and triggers its first run (it has never run).

`feedback.py` learns (1) **router weights** — which agent per task_type — and (2) **role ↔ backend
fit** — which LLM per role. Both return to the next cycle. Surface (2) is wired through role runs:
`feedback.record_role_run()` records a `task_type='role:<name>'` decision, and the downstream run's
outcome comes back to that role run over an **accepted influence edge**. That link forms automatically at
the dispatch seam — the accepted `role_run_id` is stamped onto the dispatch
(`dispatcher.delegate --influenced-by-role-run-id`, emitted into the plan by
`redirect_plan.attach_role_lineage`), `feedback.record_run()` writes the `influence_type='role'` edge, and
`feedback._propagate_outcome_lineage_in_conn()` back-propagates the acting run's terminal verdict when it
lands. `feedback.join_role_to_outcome()` is the manual equivalent for links made after the fact.
Attribution is to the ACTING run: only an `accepted=1` edge back-propagates, so a role whose proposal was
rejected records the disagreement and inherits no PASS. The role inherits the acting run's exclusion as well:
an outcome in `feedback.LEARNING_EXCLUDED_FAILURE_CLASSES` trains neither surface. That set holds an infra
death (`transient_infra`: a run whose done marker says the AGENT died by signal, or since 2026-10-04 one
the provider refused before any work, read only from codex's own `turn.failed` event, the one log that
can show nothing ran. Until 2026-10-04 the dispatch wrapper wrote its claim release's exit status into
that marker instead of the agent's, so a marker without `rc_of` is never read as a death; no stage,
component or surface moved, so the loop diagram is unchanged) and, since 2026-10-04,
`unattributed_closing_pr`: outcome ingest found no PR on any candidate branch of a delegate whose issue
a PR closed, so it records the run as over with no verdict rather than as a failure. A PR closed the issue only if it merged by the time the issue closed: GitHub lists every PR that links an issue, including ones created after it closed, and those are named and not counted (an unread merge time leaves the run unanswered). The same day it gained `unattributed_delegation`: a remote delegation is credited
with a PR only when the PR is its own (the labelled PR, or `{agent}/issue-N`), settled after the label, and
keepalive's own runner records (`runner-reservation`/`runner-completion`/`runner-dispatch` PR markers from
trusted writers) show a completed round of the labelled agent on it since the label; otherwise the settled
run is over with no verdict, and so is a delegation whose issue closed with no PR of its own and no closing PR,
since its agent never had a PR to run on (a local run, which did run, keeps that case's FAIL). Until then ingest credited the first PR on any agent's or lane's branch, and
none of the 9 merged delegation PASS rows was the labelled agent's work (no stage, component or surface
moved, so the loop diagram is unchanged). The merge guard's own outcome patch keeps to that rule: it
credits the latest remote run on the merged PR only if that run is not a delegation (a keepalive run is
its PR), and leaves a delegation with no outcome for ingest to decide, through the one predicate both read
(`outcomes.needs_delegation_guard`). Until 2026-10-04 it credited whichever remote run was latest, and
ingest never re-decides a row already merged and pending durability, so a delegation's merge PASS would
have skipped the guard for good (latent: its 2 rows were keepalive runs; again no stage moved). A local run's candidates start with the branches it pushed from its own worktree, which its completion step reads from git's reflogs (`pushed_branches.py`, the Brain table `run_pushes`): a PR there is credited only if the run opened it (head == branch, created at or after the run started), and a run with no usable record resolves exactly as before (again no stage, component or surface moved). Since 2026-10-05 a local run's own PR closed unmerged is not yet its FAIL: the opener lane rehomes a PR keepalive cannot drive into a replacement at the SAME head commit on a registry branch and closes the old one, so ingest first reads which PRs linked to the run's issue carry the closed PR's head (`outcomes.judge_replacement`, one GraphQL read). Exactly one, merged after the run started, for a PR the run opened (created at or after its start), is the run's merge, pending durability and named `replacement PR #M merged` for the sweep, and the PR's own keepalive run keeps its verifier evidence (`durability_sweep._verifier_claims`); a replacement with different commits is different work and the FAIL stands, and so does an issue GitHub says does not exist; an open carrier waits as the run's own open PR would; an answer that cannot single one out (several carriers, a list cut at the read's limit, a run or closed PR that cannot be placed in time, a PR older than the run) is `unattributed_replacement`, in the excluded set; an unanswered read is retried. Until then 5 of the 9 local closed-unmerged FAILs of the 90 days, all codex, were runs whose head had merged that day in such a replacement. The rows written before are re-judged once each by `outcomes.recheck_replacements` after the local ingest, only for the PR each FAIL was written about, behind a snapshot of the whole outcome row and its `record_outcome` completion events (`outcomes.py --undo-replacement-recheck` restores both), `ORCH_REPLACEMENT_RECHECK=0`, and an owner question whose newest answer stops it when it says "decline"; a row it cannot decide within 7 days keeps its FAIL with the reason. A remote delegation's row is unchanged. Since 2026-10-11 a KEEPALIVE run's own PR closed unmerged gets the same read before its FAIL (`outcomes.keepalive_replacement`): the closed PR's view, then the same query once per issue it links in its repository, judged by the same judge with the run's start at the PR's creation, since a keepalive run IS its PR. But the carrier is recorded as its own keepalive run with its own verdict, so a PR carrying the closed head (merged after it opened, merged before it opened, or still open) ends the run with NO verdict, `carried_by_other_pr`, in the excluded set: a PASS would count one delivery twice. A replacement with different commits, or a PR that links no issue, keeps the FAIL, marked. Both writers read: `keepalive_outcomes` before a row's first outcome, and remote ingest for a keepalive row recorded while its PR was open. A read GitHub did not answer writes nothing until `REPLACEMENT_RECHECK_HORIZON_DAYS` after the PR closed, then keeps the FAIL with the reason; each summary prints `keepalive_replacements` with `waiting` beside `drains_by`. Until then 16 of the 99 named-agent keepalive FAILs of the 90 days were such PRs (14 rehomes: codex 10, claude 3, cursor 1; 2 opened on work that had already merged), and every carrier with a Brain row had its own PASS. The rows written before are re-judged once each by `outcomes.recheck_keepalive_replacements` after the daily keepalive ingest, named-agent rows only, behind its own snapshot (`keepalive_outcomes.py --undo-replacement-recheck`), `ORCH_KEEPALIVE_REPLACEMENT_RECHECK=0`, and its own owner question (again no stage, component or surface moved; the diagram is unchanged). Also since
2026-10-04 the set holds `unjudgeable_merge`: the durability sweep (`durability_sweep.find_merge`) judges only
THE merge a row recorded, a direct PR target or the one merge on the run's own branch, and closes a row with
no such merge as durability `unjudgeable`. Until then such rows were re-skipped on every run while their
`pending` merge scored as a provisional PASS. Every row the sweep leaves pending names its drain (grace, retry,
fix search, acting run), and each run prints pending beside drainable. A role run's verdict still comes over its role edge,
so the sweep judges role runs after their acting runs (again no stage moved; the diagram is unchanged). The same
day the set gained `broke_later_unchecked`. The broke-later check now reads each repo's fix PRs ONCE per run, from
the oldest merge being judged, whole (one merged-date range qualifier, split past GitHub's 1,000-result cap), and
a merge that read did not reach is never `durable`: it waits under the `fix_search` drain and closes as
`unjudgeable` with that class seven days after the first run that missed it. Until then the read was the 200
best matches of a repo's whole history, so in the two repos with more fix PRs than that a merge's own weeks were
read by chance, and 436 rows were judged durable on an unread window; each run now prints how many merges the
read covered and how many it did not (again no stage moved; the diagram is unchanged). The rows already recorded `durable` on the cut-short read are read again by the same sweep, by the owner's decision: each one up to its own verdict's moment, so a fix named by then makes it `broke_later` and otherwise only the note changes. Each run prints `truncated N` until none remain; `durability_sweep.py --undo-truncated-recheck` restores the snapshot it took first, and `ORCH_DURABILITY_TRUNCATED_RECHECK=0` stops it. Since 2026-10-05 the `retry` drain has the same bound on the same per-row clock: a merge lookup or a revert check GitHub never answers (a renamed or deleted repository, lost access) is asked again by every run for `durability_sweep.RETRY_HORIZON_DAYS` from the first run that went unanswered, then closes as `unjudgeable` with `unjudgeable_merge`, the class an answered revert check that cannot decide already gets. Until then such a row stayed pending forever, scoring as a provisional PASS and counted drainable (latent: no row was in it). A clock lives only while its row stays unanswered, and each run prints the next retry close beside drainable (again no stage moved; the diagram is unchanged). Since 2026-10-12 a later fix PR makes a merge `broke_later` only where a sentence naming it STATES a repair (repairs, follows up, reverts, corrects; `durability_sweep.reference_relation`); one that names it without saying how closes it as `unjudgeable` / `broke_later_unstated`, never durable. Until then any `#N` in a fix-titled PR counted, and 87 of the 129 naming pairs behind the 134 live `broke_later` rows were siblings, rebase bases, coverage-round targets or "Related Issues/PRs" links. Those rows are judged again by the same sweep over their own verdict's window, print `bare-reference N` until none remain, share the truncated re-check's undo log, and stop on `ORCH_DURABILITY_STATED_RECHECK=0` (no stage moved; the diagram is unchanged). This keeps role learning separate from normal
implement/review weights while still using the same `relearn_quality()` machinery. Since 2026-09-21
that machinery reads the fleet's keepalive outcomes (`assignment` `assigned`/`none`) as well as the
tool's own `experimental` rows, under the 2026-08-29 broke-later detection floor the receiver rail
already applies, and imputes rather than reads an agent's near-empty cost telemetry; every rationale
records `population=`, `fleet_rows=`, `pre_detection_skipped=` and `telemetry=`
(`ORCH_RELEARN_FLEET_ROWS=0` restores the experimental-only population). Since 2026-09-22 cost has ONE
scale (`feedback.COST_SCALE`, list-price USD): only whole-run sources (`COMPLETE_COST_SOURCES`) with
coverage of at least `MIN_COST_COVERAGE` of an agent's telemetry-eligible runs are measured; partial
traces read as UNMEASURED and are imputed from the agent's own task-type row; a priced cost subsumes
the token term and is charged in row units so the tuned penalty survives the change of currency.

**A review run is graded by what became of the merge it judged (2026-11-27, P3 part B).** Every
`task_type='review'` run is an offload. On the live Brain, of the 2,017 such runs since 2026-11-10,
34 had an outcome, all research-program word counts, so neither learner nor the comparative LP could
rank families on review. The largest caller is closer-core's judge (838 of them): for an issue whose
PR merged while the verifier did not PASS, it decides `close`, `evidence`, `repair` or `followup`, and
the closer acts on it. The decision and the PR lived only in the closer's ledger row, dropped when the
target completes, before the sweep judges the merge. `review_outcomes.py` (a rail, every tick, local
reads only) copies each ledger judgement that carries a Brain run id into the Brain table
`review_decisions` (decision, `repo#issue` and `repo#pr` from the ledger KEY, never prose; only for a
`review` run whose own `subject_id` is that issue), then grades a `close` decision by the durability
the sweep gave the merge of that PR on its own run rows: `durable` is PASS, `broke_later` /
`reverted` / `reopened` / `reworked` / `abandoned` is FAIL, an `unjudgeable` merge gives the review
run `unjudgeable_merge` (excluded), and a `pending` merge waits for the sweep, its drain. The grade
is an ordinary outcome row on the review run, so `relearn_quality` and the comparative LP read it
like any other. `evidence`, `repair` and `followup` decisions (57% on that window) have no rule yet
and are counted, never graded; until they do, the learners see `close` precision for review.
The ledger read alone lost 27 of the first 40 judge runs after deploy (the closer replaces or drops
the row before the hourly tick), so a second source reads both lanes' append-only `rounds.jsonl`
every tick, history included: the item's `judge.run_id` (both lanes write it from 2026-11-27), or
for older rounds the one same-agent `review` run on that issue inside the round (two are
`ambiguous`, skipped). The opener's judge is the second producer: a `start` the round acted on is
graded by the merge of the PR the opener linked to that issue, with the same rule; it grades the
start together with the work that followed. Lever 4 (2026-11-27) grades two more decisions by a
GitHub fact (one GraphQL batch per pass, only for decisions not yet final; no answer writes nothing):
a closer `followup` by the fate of the issue it filed (the lane writes the number into the filing
round item) — closed `NOT_PLANNED` / `DUPLICATE` is FAIL (`abandoned`), closed by merged PRs the sweep
judged `durable` is PASS, open or pending waits, a failed follow-up merge is not graded, a `[backlog]`
route has no rule; and an acted opener `done` by a reopen — reopened is FAIL, closed for the sweep's
`GRACE_DAYS` is PASS. Opener `park`, an unfiled `followup` and every `offload` task-type run remain
ungraded; the measured reasons are in the `review_outcomes` module docstring (2026-12-17/18). Closer
park triage is graded by the owner's rules of 2026-12-17 (#1899; PARK TRIAGE in that docstring). Closer `repair` / `evidence` are graded only where the lane
closed the issue on them (2026-12-17, `closed_on_claim`): a `close-met` whose commands passed, on the
merge the judge saw (`evidence`) or on the repair PR (`repair`), graded by that merge with the `close`
rule; any other one is NO_OUTCOME_RULE `not_closed_on:<decision>`. Three joins were widened the same
day, each to a machine fact: a merge also counts from a run on the PR itself that names the PR in
its target with no `pr_number` (local delegates; 41 decisions waited forever without it); a round
with two or more same-agent runs takes the latest run whose own offload log answered the decision
the round acted on (all 155 `ambiguous` rounds resolved; a round no log answers stays `ambiguous`);
and an opener `start` whose PR the sweep closed `abandoned` with nothing merged is graded by the
issue's own fate with the follow-up rule (a closer `close` on such a PR is counted, final, no rule).
`review_outcomes.py probe` prints the chain per family for both judges, one line per graded rule, and the pass number (graded
closer-judge outcomes on runs made after the first deploy). Kill switch `ORCH_DISABLE_STEPS=review-outcomes`; rollback `review_outcomes.py
restore` deletes only its own rows (notes prefix). The loop diagram gains one feedback chip.

**Value-chain row `review-outcomes` (2026-11-28).** It is declared in `capabilities.KNOWN_DECLARATIONS`,
and `review_outcomes.value_chain` is the one computation that the monitor row, `acted_on_index` and the probe
read. Demand is lane-judge runs (both judges' offloads); invocation is those with a recorded decision;
usable is graded PASS/FAIL; acted_on is a lane-judge pick whose `route_decision` names `learned_bucket
= review` with `learned_n_obs > 0`, made after the first relearn that carried grades (the first
`route_weights` version written after `PASS_SINCE`); outcome is those picks graded since, success PASS.
Set beside outcome: `excl`, `sweep` (a graded kind not labelled yet) and `ungraded` (no decision, or
repair/evidence/park). Before this row existed the grades had no acted-on step at all, which is how the
`role:adjudicator` break went unseen. The build pass number is printed by the probe as `judge picks
from graded weights N / 20`; it waits on the weekly relearn, which runs while it is closed.

A third, coarser feedback surface re-keys pattern mining to the fleet rather than to this tool's own
completion events (which require a research-subject identity the fleet's work never carries, so the
miner accepted 0 of 5,770 events). `fleet_shapes.py` — a rail, daily — groups merged fleet PRs by
commit type, label family and the path classes they touched, and measures broke-later, hours to merge,
cost and commit count per shape and agent. It is what lets the advisor's `repeated_pattern`
precondition answer from data (codemod-campaign is offered where a shape recurs across repos), and it
is the population a shape-keyed router would learn from. It feeds no weight table directly.

Sandboxed rail-contract verdicts use `fixture_observed` with ranking weight zero. The existing
capability ledger retains these passes separately from production useful outcomes; selection
promotion/demotion ignores the fixture trial's offer and invocation. Historical contract verdicts
are corrected by `capability_propensity.py migrate-fixture-provenance` with idempotent append-only
`fixture_provenance_amendment` events. Original events remain available, and the usage report prints
`production useful N / fixture passes M` in the same 90-day window. This adds no dispatch authority.

Lane-invoked capabilities have a separate explicit bridge to fleet outcomes. `trigger` and `useful`
can record `--deliverable owner/repo#N`; the positive verdict captures the capability version then.
`capability_outcome_bridge` joins that structured key to a keepalive run's exact target and writes
a versioned influence edge only when the run has a completion event. It does not infer attribution
from prose or from a capability merely being offered. `capabilities.py usage` reports all-time
`fleet_edges`, which counts edges rather than independent durable successes.

**A capability inherited from a role takes the role edge's arm (2026-10-11).** A role run's
capability attribution moves onto the run its role edge points at. `record_run` does this when a
dispatch carries an accepted role, and `capability_outcome_bridge.backfill_role_capability_edges`
repairs the history daily. Until 2026-10-11 the bridge joined ANY role edge and wrote an ACCEPTED
capability edge, so a run that went ahead against its role credited the role's capability with its
outcome. On the owner's Brain that was 334 of the 361 edges the bridge had derived:
- 329 came from the rejected edges the tick wrote for refused delegations, which #491's migration
  deleted. No run acted on that advice.
- 5 came from the 3 rejected role edges that remain.

The 329 were 104 of role-triage's 128 accepted-arm terminal outcomes in `capability_effectiveness`,
and 130 of offload's 206.

A rejected role edge onto a RECORDED run now derives a COUNTERFACTUAL capability edge. That is the
control arm `capability_effectiveness` compares the accepted arm against, and until now no
capability had one. The edge carries exactly the observational grade its role edge was given
(`outcomes.backfill_triage_disagreements`), and nothing back-propagates over it. Both inheritance
sites (`feedback._capability_attribution_of` and the bridge) inherit accepted attribution only, and
the bridge's outcome heartbeats (`collect`) read accepted edges only.

A once-only migration in `feedback.py` (`influence_edges.rejected-role-capability-edges-2026-10-11`)
deletes the 334 rows and keeps them in its marker. The bridge's next pass derives the 5 from real
delegations as counterfactual edges. `feedback.py restore-rejected-role-capability-edges` puts the
rows back and removes those replacements. `completion_event_health` orphans fall from 220 to 125.
The rest are the `offload` association edges on advisory role runs kept on 2026-08-21, so
`dry_seam_audit` still fails on them.

The control arm starts at 2 subjects each for role-triage and offload, short of
`capability_effectiveness.MIN_SAMPLE` (5), and every one of them is learning-excluded, so none is
scored (next paragraph). It grows only when a delegation goes ahead against triage, and the dispatch
lane has been shadow since 2026-09-03. No stage, component or surface moved: the counterfactual arm
was already a column of the edge table and the comparison `capability_effectiveness` makes. The
loop diagram is unchanged.

**`capability_effectiveness` reads what became of a run from `outcomes`, and scores no outcome a
learner may not (2026-10-11).** An influence edge says which capability touched which run, and in
which arm. Its `outcome_verdict` and `durability` columns are only a copy of the target's `outcomes`
row, taken when the edge was last propagated, and nothing keeps that copy current:
- propagation runs only when a writer re-records the target, and only over accepted edges;
- the triage grader writes a counterfactual edge's grade once;
- `durability_sweep`'s truncated-recheck restore, `feedback.mark_transient_infra` and the data
  migrations write `outcomes` directly.

The three 2026-10-04 relabels moved 53 outcomes into excluded classes and refreshed none of the 54
accepted capability edges on them. So the reader takes the verdict (adjudicated, else the verifier's)
and the durability from `outcomes` when the report is made, as `capability_causal_evidence` already
does. A target whose `failure_class` is in `feedback.LEARNING_EXCLUDED_FAILURE_CLASSES` is counted
in `excluded`, beside `terminal`, in either arm, and is never scored. An arm whose
outcomes are all excluded reads `excluded_only`; an arm with unresolved nonexcluded attempts remains
`not_yet_measurable` and visible in `awaiting_outcomes`. The report qualifies its summary as
accepted-arm-only, because the control arm can still have a measured rate. Waiting cannot change
the excluded subset; those outcomes need attribution.

Measured on a copy of the live Brain after #525:

| Arm | Before | After |
|---|---|---|
| role-triage, accepted | 22 terminal on 12 subjects, durable rate 0.167 | none scored; 24 excluded on 12 subjects |
| offload, accepted | 73 terminal on 60 subjects, 0.633 | 46 on 46 subjects, 0.783; 30 excluded on 14 |
| both control arms | 2 terminal each | none scored; 2 and 3 excluded |

Both durable subjects behind role-triage's 0.167 were edges still reading PASS/durable on outcomes
since relabelled `unattributed_delegation`. No stage, component or surface moved, so the loop
diagram is unchanged.

**What an outcome says is defined once, in `feedback`, for both readers of these edges
(2026-10-11).** `capability_causal_evidence` (the lifecycle's tally) and `capability_effectiveness`
read the same edges and the same `outcomes` rows. Until this change each wrote its own predicates,
and they disagreed. Both now call `feedback.outcome_is_terminal` and
`feedback.outcome_is_durable_success`, and the lifecycle's `advisory_self` class comes from
`feedback.role_target_kind`. Re-dumping all 3,778 lifecycle rows on a Brain copy gave byte-identical
output before and after the extraction. Measured on that copy, the disagreements were:
- **An edge onto a role run.** The outcome a role run holds is a copy of its acting run's
  (`_propagate_outcome_lineage_in_conn`), and the acting run carries the same capability's edge. So
  this reader counted one delivery twice, and `_target_of` pooled every `role:<name>:*` run into one
  subject. 2,711 of its 3,653 edges target role runs. Every one of the 27 that held an outcome was
  such a copy, and each had a same-capability edge on its acting run.

  Such an edge is now an ASSOCIATION, in both arms. `advisory_self` is the role's own capability.
  `role_association` is any other capability, such as the `offload` that produced the proposal (the
  2026-08-21 decision). Associations are counted in `associations` and never scored.
- **PASS with `pending` durability.** This reader counted it as terminal and non-durable; the
  lifecycle does not count it as terminal. The rows fall into two populations:
  - 55 merges are selected by `durability_sweep._pending_merged_runs` and sit in its grace window.
    The sweep's 2026-10-11 run printed `undrainable 0`. They are `awaiting_sweep` and resolve on
    their own.
  - 38 agy-runtime-isolation `offload:*` runs never open a PR, and nothing selects them. They are
    `unresolvable`: counted, never scored, never awaiting.
- **A verifier `NON_PASS` under an adjudicated PASS.** `NON_PASS` is the fleet verifier's verdict on
  the merged commit. The lifecycle counted it as a failure; this reader counted it as a durable
  success. Among judged merges, `NON_PASS` regressed 6 of 65 times, against 2 of 79 for a verifier
  PASS and 130 of 4,535 with no verifier verdict.

An accepted arm whose edges can never be scored reads `unscoreable (...)`, never
`not_yet_measurable`. role-redirect is one: all 762 of its edges are on its own role runs, and
nothing records which run acted on a redirect proposal (accepted role edges exist only for triage,
15 of them).

| Accepted arm | #529 | Now |
|---|---|---|
| deliberate-break-verifier | 60/111 subjects, 0.541 | 55/106, 0.519; 5 awaiting the sweep (42 of the 47 pending merges carry `NON_PASS`) |
| offload | 36/46, 0.783; 30 excluded | 31/46, 0.674; 15 excluded, 1,617 associations |
| agy-runtime-isolation | 4/5 on 50 attempts, 0.8 | 4/5 on 12 attempts, 0.8; 38 unresolvable |
| role-triage | 24 excluded, `not_yet_measurable` | 12 excluded on 11 subjects, 281 associations, `excluded_only` |
| role-redirect, -prompt, -decomposer | `not_yet_measurable` | `unscoreable` (762, 8, 4 associations) |

**The lifecycle's tally scores no excluded outcome and no role run (2026-10-12).**
`capability_causal_evidence` refused a class in `feedback.LEARNING_EXCLUDED_FAILURE_CLASSES` only on
its adjudicated-FAIL branch. A verifier FAIL never read the class, so agy-runtime-isolation's 11
`transient_infra` runs trained its routing prior as failures (β 20, posterior 0.2, where 0.357 was
due). Such a row now tallies `learning_excluded`, ahead of success and failure, and is counted in
readiness. An excluded regression no longer sets `rollback_pending`.

The tally also classes `role_association` (any capability on a role run that is not the role's own)
beside `advisory_self`. Durable subjects are read from the `success` tally rather than the raw flag.
Readiness reads rework, evidence age and a gate's `min_linked_outcomes` from the SCORED rows only
(`success` or `failure`, counted in `scored_outcomes`), and only a `failure` regression sets
`rollback_pending`. On a Brain copy this moved offload's 30 `churn_unattributed` rows to 15
learning-excluded and 15 role associations, and role-triage's 12 to learning-excluded. One readiness
criterion changed: role-triage's `evidence_age`, True to False, because all of its terminal rows are
excluded or role-run copies and it has no scored evidence. Its gate had met `min_linked_outcomes` 5
with 130 such rows in the live ledger. Neither was ready before or after, since neither has a durable
subject.

**Both readers key a subject the same way (2026-10-12).** `feedback.run_subject_id` is the
lifecycle's rule, extracted unchanged: an explicit `causal_context.subject_id`, else a `subject_id`
in the routing metadata, else `runs.target`, else the run id. All 3,798 lifecycle rows on a fresh
Brain copy were byte-identical before and after the extraction.

`capability_effectiveness` used to parse the run id instead. That never handled a local run id
(`stranske__Deliverable-Render_20-gemini-<ns>`), so each attempt at one issue was its own subject.
It also keyed an `offload:<agent>:<ns>` run by its agent. On that copy the change moves one row:
agy-runtime-isolation's stated rate of 0.8 becomes `insufficient_evidence` (4 of 5 subjects). Its
five subjects had been three issues, one of them attempted twice, plus its pooled offload runs.

Every research-program offload run has the same `runs.target`, the automation's working directory.
So both readers now pool those runs into one subject. Neither the run id nor `runs.target` names the
task an offload run did; only its notes do, and notes are prose.

**A run that never merges is scored by its verdict, in a rate of its own (owner decision
2026-10-12).** An offload run opens no PR, so no sweep ever judges its durability. Until this
change its FAIL was a terminal non-durable result and its PASS could never score, so for such runs
only failures counted. On a Brain copy that was agy-runtime-isolation's 8 scored FAILs beside 38
PASSes that never counted. `capability_effectiveness` now classes a run that is not merged, whose
durability is unjudged and which has an outcome, as `no_merge`, whatever its verdict. Such a run
never enters the durable rate, which stays a rate of merges. A separate verdict rate scores it:
distinct subjects with a passing verdict over distinct subjects with any verdict, under the same
`MIN_SAMPLE`. A verifier failure under an adjudicated PASS is a failing verdict. The report adds a
"No-merge verdict" column and a `no_merge_only` list.

On the copy, agy-runtime-isolation's 46 no-merge attempts (38 passing) are all one subject (the
pooling above), so its verdict rate is refused as `insufficient_evidence (1/5 ...)`. None of 2,112
offload runs since 2026-09-01 records which task it was for, so the rate yields a figure only once
the offload writer records a subject.

The lifecycle (`capability_causal_evidence`) still counts a no-merge FAIL as a terminal failure.
This reader differs from it there, on purpose.

No stage, component or surface moved, so the loop diagram is unchanged.

The one place two LLMs touch the same task is an `agent:auto` switch, where the keepalive delegation
policy replaces a stalled agent. `agent_switches.py` (rail, daily) records each such pair in the Brain
table `agent_switches` — commits before and after the switch and the terminal outcome — from two
sources, distinguished by the row's `source`. `label` rows come from the PR's own label timeline.
`policy` rows (2026-09-23) come from the `delegation_log` in the latest keepalive state marker a
trusted writer left on the PR, read in the same GraphQL request as the timeline, because the policy
never relabels: every switch it makes is recorded only there, so a label timeline could never show
one. Each policy row carries that entry's `delegation_source` (`route_weights`, `static` or
`unknown`), which is how the Brain answers whether the exported route weights are consumed at all. A
PR whose state has not been read is reported as unread, never as zero switches. It applies no labels:
the hashed sample that once labelled an auto arm was retired on 2026-09-22, when the opener began
labelling every PR it creates `agent:auto`. The policy still picks the replacement; this surface only
makes the pair observable. (It is not drawn in the loop diagram, which is unchanged.)

## The capability layer — what the tool can do, and how a surface finds it

Consumer declarations in `capabilities.KNOWN_GATES` and `KNOWN_DECLARATIONS` name the
existing acting rail as `file.py:symbol`, including the local handover for external
workers. Resolution proves that a symbol exists, not that it acted. A declaration
with no local consumer carries `consumer_missing: true` and an explanation; this
diagnostic survives reconciliation and grants no admission waiver, lifecycle
promotion, or measured action. The admission gate retains its original grace and
enforcement rules. `test_declared_consumers_resolve_in_the_tree` guards the reviewed
bindings against prose and unresolved symbols.

### Lifecycle state is a position; maturity is the value-chain grade (owner decision 2026-12-20)

A row's `status` (`capabilities.CANONICAL_STATES`) records how far it has come through admission and
wiring: observed .. generated .. wired .. shadow .. exercised .. canary. It is **not** a maturity
signal. `active` means one thing: a **routable compiled target**, the set
`capabilities.capability_routing_decision` selects from (the router calls it on every assignment and
the dispatcher tries to invoke the selection; the advisor's `dispatch_ready` requires it). No row is
one today, correctly: no target binding exists (`capability-targets.json`).

**Maturity is the weekly value-chain grade** (`value_chain_monitor.py`, printed by `switch_review.py`):
`works` means the row delivers in its own situation (outcome and success > 0 in the 90-day window);
any other `first_break` names where its chain stops. The inventory (`capabilities.py inventory`)
READS that grade from the tick's weekly `switch-review.json` (`capabilities.maturity_grades`) and
prints it beside the state, ending with `maturity: N of M live rows graded ...; ungraded live rows K`
(K = 0 when every live row has a grade). A review that is unreadable, malformed, not measured (the
monitor disabled, or failed with no rows) or older than the switch-review cadence's own stale rule
(`cadence_registry.stale_after_seconds`) prints `unmeasured`, never `0 of M`.

**The grade is only as right as the monitor's row.** `first_break` is the first step of the chain
that reads zero, so a single success anywhere grades a row `works`. The 2026-12-21
adversarial-review uptake audit (`Audits/Orchestrator/2026-12-21-adversarial-review-uptake.md`,
F1 and F2) found rows that are wrong in both directions: `works` while invoking under a quarter of
demand, and downstream counts above the invocation count. A fix to the monitor changes maturity
with no change here, because maturity is read, never copied: since 2026-12-21 the first of those
grades `under_reached` and the second is flagged `inconsistent` in the section's integrity header.

Why the grade is read and never copied into `status`, measured on 2026-12-20: 32 of 43 live rows read
`works` and none had ever reached `active` (15 still read `generated`; of the ledger's 2,414
transitions, 2,319 were three rows re-retired by expiry 773 times each). A status that copied the
grade would be a second record of one verdict, lagging it by up to a week; and promoting a delivering
row to `active` would make the router select it, which removes that row's own influence edge in
`feedback.record_run` (`cap_id == selected_id`), so the promotion would starve the evidence that made
it. The owner chose this over promotion-on-evidence (AskUserQuestion, 2026-12-20).

**The advisor offers the grade, and `dispatch_ready` keeps its narrow meaning** (owner decision,
AskUserQuestion 2026-12-20). Every `capability_advice` entry carries `maturity`, the same word the
inventory prints (`capabilities.maturity_of`, one function for both), read once per consult, with the
review's date in `maturity_source`. `dispatch_ready` answers only "could the system run this itself"
and stays false until a target binding exists. Until this change, seven skills and the MCP tool
description read that always-false flag as "a match is never a thing to run", so a gate nothing could
open (no code promotes to `active`) was telling every consulting agent not to use what it was
offered. They now say a match the caller can run is the caller's to run, and its maturity says
whether it delivers.


This doc described rails and roles and never once said "capability", which let a whole session treat
the two axes as one. They are orthogonal:

- **rail vs. role** is *how a thing is implemented* — deterministic code, or LLM judgment behind a
  typed contract with a swappable backend.
- **capability** is *what a tool in the Orchestrator does*. It is the unit of accounting, and one
  capability routinely spans both (`adversarial-review` is role judgment, invoked by a rail gate,
  recorded over a deterministic acceptance edge).

The nine admission parts (`ADDING_CAPABILITIES.md`) are **not** the definition of a capability. They
are what must be present for one to work with this system — invocable, observable, findable,
improvable.

**Rail exercise cadence** is a shadow capability that periodically executes committed read-only or dry-run contracts against disposable fixture copies. It does not add a loop stage or change a rail into a role: it observes the existing deterministic rails, names every skipped contract, and can write machine-observed usefulness evidence only when explicitly armed.

**Two kinds, and their measurement stories differ.** *Workflow* capabilities run implementation code
and have a definable success condition, so effectiveness is a pass/fail rate. *Sub-agent* capabilities
spin out a bounded, goal-scoped agent whose backend is router-chosen, so effectiveness is **backend
fit** and needs arm + member identity. Never average across the two kinds.

### Selection: three layers, because offering is all you can do

A capability is *offered*, never mandated — the calling agent may have a better way to do the work,
and constraining it to use a tool because we built it would be worse than it choosing otherwise. So
the design problem is not compulsion, it is **raising the probability the right capability is chosen**.

The published measurements say catalogue size is the dominant factor. Selection accuracy runs
84–95% at ~50 tools, 41–83% at 200, and near zero at 740, with a practical safe zone of **10–20 per
reasoning context** and a "lost in the middle" effect dropping mid-list selection to 22–52%. RAG-MCP
measured the fix: full catalogue exposed gave **13.62%**, top-3-of-15 gave **43.13%**. Anthropic's own
subagent guidance names the same failure — auto-selection is unreliable, and a session often does the
work itself even when a subagent's description matches cleanly.

So a 40-plus capability catalogue queried generically is the 13.62% condition, and the three layers
are ordered by when each starts working:

| Layer | Mechanism | Works from |
|---|---|---|
| 1 | `capability_advisor.SURFACE_BINDINGS` — declared, per surface and per PHASE of a long surface, 3–7 entries each with its reason; `CONSULT_SITES`, which declares who actually ASKS at each surface; plus `CAPABILITY_PRECONDITIONS`, which explains an offer without changing it | day one; no classifier, no history |
| 2 | `capability_propensity.rank` — attaches each capability's measured usefulness; its ORDERING was retired on 2026-12-23, so what the task names comes first, then the declared order | first resolved trials |
| 3 | `capability_advisor.learned_associations` — corrects the table from what a surface actually reaches for | once observations accumulate |

Layer 1 is a **rail**: a declared table plus a deterministic keyword classifier, no model call. The
committed table is the seed (tool); instance promotions live in the ledger (evidence).

**Layer 2's ordering is retired (owner decision, 2026-12-23).** Of 139 recorded consults with a choice of
bound capabilities, 137 went to automated steps, which read every offer whatever its order, and 2 to
sessions. The ranking changed the top offer 30 times, 3 of those were used, and none reached a judged
outcome. `rank` still attaches the scores and returns the caller's order while
`capabilities.DECLARED_RETIREMENTS` names `capability-propensity`
(`capability_propensity.ordering_retired`); `advise` returns bound capabilities in the order
`SURFACE_BINDINGS` declares them. Removing that entry restores the ordering, which would matter if a step
ever had to pick only some of its offers.

**Layer 2's value chain (#1942).** The weekly switch review reads recorded advisor consults with at
least two returned bound candidates, once per existing advice digest. The match records carry the
bound order before and after propensity ranking, with the same repository warning order in both.
`usable` counts a changed top candidate. `acted_on` counts a subsequent trigger on that changed top
candidate. An explicit PR on that trigger joins to the existing Brain outcome, where judged merged
deliveries count as outcomes and durable verified passes count as successes (triggers without an
explicit PR deliverable do not erase joined PR outcomes, and keep zero unmeasured). Older offers
without both orders do not establish a measured population.

**Routing and invocation refuse expired rows read-only.** `capabilities.capability_expired` (the `now >= expiry` boundary, applied without mutating the row) makes `capability_routing_decision` reject an expired row as `expired` with the baseline fallback, and compiled invocation refuses at the stricter of the ledger `expiry` and the artifact `expires_at`, plus on a declared `kill_switch` or a pending rollback (`rollback_pending`), before any producer runs and with no invocation or consumption edge written.

**A hold ends when its condition completes; its expiry is the stop rule (2026-12-07).** A hand
renewal (`capabilities.py renew --condition`) names its completion condition: a probe registered in
`renewal_conditions.PROBES`, the measure it decides, its source, and what a failing settlement does
(`on_fail`: `retire` or `report`). `capabilities.pending_condition` is the one predicate for a held
row. `renewal_conditions.settle` is its reader: a daily tick step (`renewal-conditions`) and the
weekly `switch_review`, ahead of auto-renew, run each held row's probe and settle the row the first
time its condition completes, whatever the date. `switch_review` writes the real ledger only when
the tick passes `--settle-renewal-conditions`. Any other run of it reads without writing, because a
live clock does not mark the tick: a test that drove its CLI once wrote this branch's attachments
into the live ledger. A pass renews through `renew` and stays under every
`renewal_blocker` rule, so a refused renewal keeps the row to its expiry and records why. A failing
`retire` condition retires the row as a decision (`cause: "condition"`). A decision taken after the
hold settles it as `decided`. Each settlement appends one `condition_settled` event. When the stop
rule fires first, the timeout event records `condition_never_arrived`, and the condition stays
pending: a later pass still brings the row back. The 13 renewals of 2026-10-04 had no recorded
condition. Each received, once, the measure decided for it that day (`renewal_conditions.MIGRATION`).
The reader prints `completed but still held N`, which is 0 after any applying read, beside the held,
waiting, unmeasured and never-arrived counts. An unreadable ledger prints `NOT MEASURED`, and a probe
that cannot read its source reports `unmeasured`, never a fail. `ORCH_RENEWAL_CONDITIONS=0` makes the
reader read-only.

**Binding prioritises, it never conceals.** Unbound capabilities are still returned, ranked after the
bound set and flagged `bound: false`. A concealed capability could never be selected, so it could
never earn the evidence that would bind it — the gate would starve its own drain.

**The reported bound set is the OFFERED one, and the rest of the declaration is named (2026-09-23).**
`bound_count` and `bound_capabilities` describe what the answer offers. A declared binding whose row
is not live (`capabilities.NOT_LIVE_STATES`) or has no ledger row on this machine is never offered,
so it is not counted either: it is named beside the count, `bound_not_live` by status and
`bound_unregistered`, so the three always partition what `binding_for` returns. Until then the
classified path inserted live rows only while reporting the raw binding, so a retired bound row read
as bound and never appeared, and the classification-miss path filtered the same rows with its own copy
of the rule; one live map now serves insertion, annotation, the bound-first partition and the report
on every branch. Direct entry follows the same rule: the dispatcher-derived map knows nothing about
the ledger, so a retired target is not offered as `entered_directly`. Latent when fixed (the ledger's
one not-live row was bound nowhere), but a clean runner has 31 bound ids with no ledger row, which the
classified path had been counting as bound.

**A row the code declares exists from the first writing load (2026-10-06).** Every writing load seeds
each `KNOWN_GATES` entry and each `KNOWN_DECLARATIONS` entry that declares a status
(`capabilities.declared_row_ids`), at its declared status and never `active`, so a declared capability
lacks its row on a machine only until that machine's first tick of the tree. Until then such a row
was registered only by a caller its own module wrote, which ran only after deployment. For
`value-chain-monitor` that made the pre-sync verdict refuse the very sync that would deploy the
caller (`docs/MIRROR_SYNC_PATCH.md`). (No stage, component or surface moved; the diagram is
unchanged.)

`closer-core` is declared wired: switch review reads its latest round's fleet-plus-scope demand, windowed nonempty rounds and usable target dispositions, and its versioned `issue_closure` Brain outcomes; the external controller hook owns invocation and rollback.

`local-loop` is declared wired the same way (2026-11-09): its situations are the PRs labelled `agents:local-loop` created in the window, read from GitHub and not from the loop, so a silent loop reads a break before invocation and never `no_situation`; invocation and usable come from its state files (PRs it ran a round on, PRs it finished); acted on, outcome and success are the Brain's `keepalive:<repo>#<n>:<agent>` runs for the finished PRs, classified by the one outcome classifier, so a finished PR closed unmerged is an outcome and never a success. One `invocation` heartbeat per applied tick; the external controller hook owns invocation and rollback.

`opener-core` and `sync-core` are declared wired the same way as `closer-core` (2026-11-09), each read from its own round journal (`~/.codex/orchestrator/<core>/rounds.jsonl`) and never from GitHub, so the two rows add well under a second to switch review. An unread journal is unmeasured (`evidence UNKNOWN`), a readable one with no rounds in the window is a measured zero; never one sentinel for both. **opener-core:** situations are the issues its rounds considered plus the issues it started (so invocation is never above demand); invocation is issues started (`start`, `retry-start`, or still `starting`); usable is started issues with a linked PR (`pr-linked`, `already-pr_linked`; the core's own invite placeholder is not usable); acted on is those closer-core's rounds carried (the hand-off to the closer lane); outcome and success are closer-core's versioned `issue_closure` Brain rows for those issues by the one classifier (success: durable PASS), and a handed-over issue with no closure row yet is `open`. **sync-core:** situations are the generated sync PRs it observed (`not-a-sync-pr` is none); invocation is those it classified; usable excludes `error`, `waiting` and the `*-unavailable`/`unclassified` reads; acted on is a hand-off filed, a frozen refresh dispatched, or `ready-for-maint71`; outcome is an acted-on PR merged (`delivered` or `delivered-mismatch`), success is `delivered` (merged blobs verified identical on main), a closed-unmerged one is `nomerge`; a PR that merged with no sync-core action is printed beside the row and never counted as its outcome. Neither core records a ledger heartbeat yet (closer-core does, in `record_heartbeat`), so admission reports their heartbeat missing until the cores add one; the rows themselves need none.

**And a binding is only half of layer 1: `CONSULT_SITES` is the other half, and nothing declared it
until 2026-08-23.** `SURFACE_BINDINGS` says which capabilities a surface should be offered; nothing
said which surfaces are ever ASKED, and the two are independent — from a capability's point of view,
a binding to a surface no caller consults is indistinguishable from no binding at all. Measured over
the 43-row ledger: `ci` bound two capabilities and no caller anywhere consults a `ci` surface;
`opener-lane` and `closer-lane` bind ten between them and both lane prompts consulted the advisor with
**no `--surface`** (those Codex prompt lanes were retired on 2026-11-09; the rebuilt lanes consult it
only at a lane decision point, see "Lane decision points" below), so `binding_for("")` returns `{}` and the declared set never reaches the caller it
was written for. `repo-audit` is the control case — never consulted under its bare name, and
correctly so, because every consult happens at a phase key whose resolution merges the parent's
entries. So "not consulted" is a defect only for a key that is not a PREFIX of a consulted key.
A consult site is a **falsifiable claim about a file**: the selftest opens it. Present-and-no-longer-
naming-its-surface is DRIFT and fails; absent on this machine is *unverified*, never refuted — the
same "no ledger, no verdict" rule `capability_admission.commitments()` uses, because treating absence
as refutation would strand every skill-bound capability on a fresh clone.

**A surface therefore has exactly three declared states, and a fourth is a selftest failure.** It is
consulted (`CONSULT_SITES`), it deliberately binds nothing (`NO_BINDING` with the reason), or it holds
bindings nothing can reach and that is recorded with the reason and the fix (`KNOWN_UNCONSULTED` —
currently `opener-lane` and `closer-lane`, whose fix is a `--surface` flag in a lane TOML outside this
repository). Bindings nothing can reach that nobody wrote down is the fourth state, it is what `ci`
was, and it is invisible until a capability is stranded on it — so it now fails naming the SURFACE,
not just the capability. `KNOWN_UNCONSULTED` is a record and not a waiver: a capability bound only
there still fails requirement 9. A fixed entry may not linger either; a stale one fails, because a
cached reason outliving its evidence is the prose-cache defect under a different hat.

### Lane decision points (`lane_hooks.py`, 2026-11-29)

**Why.** The rebuilt opener, closer and sync lanes are deterministic Python, and none of them consults
the advisor: the consult lived in the retired Codex prompt lanes, where an agent could take or ignore an
offer and was trusted to record it. The capabilities that delivered value to the lanes were the ones code
called at a fixed moment. So a lane now calls `lane_hooks.at_decision(<lane>:<decision>, ...)` at a named
decision point, and the offer, the split and the record are code's, not an agent's.

**How.** The surface is the hook name; `SURFACE_BINDINGS` says what is offered there and `CONSULT_SITES`
names the lane file that calls it. For each bound capability a **preparer** (`lane_hooks.PREPARERS`) builds
what invoking it would add HERE, before the arm is drawn, so both arms come from one population: nothing
to add is `not_applicable`, no preparer is `no_invoker`, and neither gets an arm. The arm is a pure
function of (hook, capability, target): `invoke` on all but `ACTIVE_HOLDBACK` (20%) of eligible targets,
else `hold`. It is recorded
at assignment, intention to treat, through `capability_propensity` (`invoke` a trigger, `hold` a decline
of kind `deferred`, both carrying `{lane_hook, arm, target}`), so there is no new store. `compare()`
reads the lane's OWN outcome per target: for the closer, its disposition in
`$ORCH_STATE_DIR/closer-core/outcomes.jsonl` (`met` True, `followup`/`parked` False, `obsolete` or none
unjudged), not the Brain's durability, which is ~97% and lands days later.

**First hook: `closer:repair`.** closer-core `start_repair` calls it after the holder check and before
`run_dispatch`, for repair and continuation briefs (a salvage brief goes to `closer:salvage`). Bound: `runtime-ac-checks`, whose
preparer runs `runtime_ac.author_issue_spec` and, on the invoke arm, puts the issue's named acceptance
commands into the brief ahead of the delivery rules. Demand (2026-11-01..29): 294 issues reached a repair,
88 ended follow-up or parked. Measured on the live issue bodies of the 84 issues sent to repair
2026-11-15..29, the preparer had something to add for 71; 10 more name shell commands it does not read
(it reads literal pytest nodes only), e.g. stranske/Workflows#5557, the first live call, `not_applicable`.
Switched on 2026-11-29 (`lane_hooks: true` in closer-core's `config.json`; `false` turns it off).

**Second hook: `opener:start` (2026-12-03).** opener-core `Round.start` calls it after the router picks
the agent and before the start; a LOCAL start's invoke-arm text is appended to the brief. A remote
(keepalive) start has no brief, and until 2026-12-13 it was never offered (472 of 835 recorded starts were
local; 37 of 119 from 12-09 to 12-13 were remote). Since then `run_lane_hook_start` writes the invoke-arm
text into the issue's scope section, between `lane_hooks.LANE_BRIEF_START`/`END`, because keepalive's prompt
carries the Scope, Tasks and Acceptance that PR metadata copies from the issue (Workflows
`docs/keepalive/GoalsAndPlumbing.md` §6, §12). `lane_hooks.scope_with_brief` places it by Workflows'
`issue_scope_parser.js` rules, so Tasks and Acceptance parse unchanged. A remote start draws no arm when the
issue has no scope section or the mirror predates the helper, and `repo-playbook` is not applicable there
(the dispatcher applies it, and a remote start has no dispatcher brief). Neither is a brief that runs a tool on
this machine (`lane_hooks.names_local_path`: testgen-lane's gate and frontend-verifier's tool), which a hosted
runner cannot follow. Its outcome is the closer's disposition for the same issue after the start
(`OUTCOME_READERS["opener"]`). Gated by `lane_hooks: true` in opener-core's `config.json`.

**Evidence that set both hooks to `required`: a paired replay, not the live arms.** The live arms could
not reach a verdict in time: one decision point at ~4-9 repairs a day, and at a 65% base rate a 10-point
uplift needs ~182 judged per arm. So the situation was generated instead (`~/.codex/orchestrator/replay-trial/`):
closed fleet issues whose merged PR touched every test the issue names, with controls run first (the named
commands fail at the base commit plus the PR's test files and pass at the merge commit; 185 of 327 usable).
Each pair runs one agent twice from the base commit in a fresh clone without history, arm A with the issue
alone and arm B with the issue plus the `runtime_ac_commands` block, and scores both by overlaying the
merged PR's test files and running the named commands. Result (2026-12-03, 159 pairs on cursor, vibe, muse,
gemini): B passed 93, A 78; 21 discordant, 18 favour B; one-sided sign test p = 0.0007. Pairs where an arm
made no change (27) were dropped; one of them favoured B, so dropping is conservative. The state file
records `required` with that evidence for `closer:repair` and `opener:start`; the 10% hold arm stays the
drain, demoting either one when it reaches 30 judged and the uplift is gone.

**The replay harness (`replay_trial.py`, part of `abcd-experiment`, 2026-12-03).** The same method as a
module for any brief-level capability: a capability qualifies when it has a preparer in
`lane_hooks.PREPARERS` (what it adds to an agent's brief for an issue). A trial names a BASELINE arm and
CANDIDATE capabilities; each candidate runs as baseline + candidate, and all of them compare with one
shared baseline run, so k candidates cost k + 1 runs per issue, not 2k. Every arm run is stored once
(`$ORCH_STATE_DIR/replay-trial/arms.jsonl`, the 2026-12-02 pairs read in place) and reused by any later
trial on the same issue and agent. An issue keeps its agent across trials; different issues run on
different agents at once. Verdict per candidate: one-sided exact sign test on discordant pairs,
Holm-adjusted across the trial, with counts per agent, because the effect is backend fit (2026-12-03:
cursor +8, vibe +6, gemini +1, muse 0). Each clone is removed after scoring and its diff and log are kept
(the first trial left 118 GB). Replay runs never reach the Brain: they are reconstructed work. Prepared so
far: `runtime-ac-checks`, `deliberate-break-verifier` (the break-then-revert proof asked of the agent
before it pushes) and `repo-playbook` (`repo_knowledge.context_for`; it covers 6 repos).

**Active by default, retired on evidence (owner direction, 2026-12-06).** Every capability bound at a hook
is ACTIVE from its first call: invoked on all but `ACTIVE_HOLDBACK` (20%) of eligible targets, and the
held-back fifth exists only to measure the effect on the lane's own outcome. This replaced the 2026-11-29
design (`offered` at 50%, promoted to `required` within a cap of 2 per hook and 6 overall), which made a
capability earn activation before it could act. States per (hook, capability): `active` (default; the
legacy `offered` and `required` read as `active`), `retired` (invoked on only 20%, so evidence keeps
arriving), `vetoed` (never invoked until cleared, `lane_hooks.py veto <hook> <capability>`).
Improvement comes before retirement: `capability_improvement` raises an owner question once both arms hold
15 judged targets and the invoke arm does no better. The weekly switch review (`lane_hooks_section`)
proposes retirement when both arms hold `MIN_PER_ARM` (30) judged targets and the uplift is still <= 0; the
proposal applies after `PROPOSAL_DAYS` (7) unless vetoed or the uplift recovers, else it is withdrawn. A
retired capability reactivates when its uplift reaches max(`MIN_UPLIFT` 10 points, 2 standard errors).
There is no cap on active capabilities: retirement on evidence is the bound, not admission.
`lane_hooks.py coverage` prints the pass number for the program, `hooked: K of 18` lane-fit capabilities
with an arm assigned, and names each one's first missing step (`unbound`, `no_invoker`, `no_arm_yet`).

**Verdict bars and their reach (2026-12-20).** The arm comparison above reads the lane's binary "issue
met", which succeeds about 84% of the time anyway: with a 20% hold arm a +10-point uplift needed 38-178
judged per arm, a +16-point ceiling hid anything larger, and only 30-60% of assignments were ever
judged, so on 2026-12-20 no hooked pair could reach a verdict on a useful timescale. Each pair now also
carries a pre-registered VERDICT BAR on a more sensitive measure, read for both arms from records the
lanes already write: **clean delivery** (`lane_hooks.clean_outcome`), meaning the hook's success
disposition inside 7 days of the decision, no closer `repair-dispatch` beyond the decision's own, no
not-met disposition after it, and no `broke_later`/`reverted` label on the merge
(`durability_sweep` rows in `feedback.LEARNING_EXCLUDED_FAILURE_CLASSES` read as unknown). Each
assignment is read once, when its window closes. Its first closed-window result is kept in the hook's
review state (`verdict_bar_results`), so a durability label that lands later cannot change evidence
already counted, and assignments made after the stop date are not evidence. Damaged repair evidence
or an unreadable Brain makes the pair `unmeasured`, never clean. Pooled base rates were 0.28-0.44, and 98% of window-closed assignments were judged. The bar
(`CLEAN_BAR`) is a one-sided exact Fisher test, p < 0.05, at 140 invoke and 35 hold judged. That gives
exact power >= 0.8 for +25 points at any hold rate from 0.10 to 0.65. It counts assignments from
2026-12-21 and stops on 2027-03-21, one 90-day evidence window. The owner's two earlier bars
(`PREREGISTERED`) keep their own measure and n. A reached bar is frozen in the hook's review state.
Each review line projects when both arms reach their n from the pair's arrival rate over 14 days
(`bar_reading`, `reach`), and the review's last line is the pass number: `verdict bars reachable by
their stop date at the measured arrival rate: K of N hooked pairs`. That line names every pair that
cannot reach its bar. Such a pair needs a better situation, not more waiting. The bar is read-only:
`decide()` and the retirement protocol are unchanged.
Owner decisions the same day, all data in `lane_hooks.py`:
- `EVEN_SPLIT`: cross-repo-coordination and role-triage at opener:start draw 50/50 against
  `CLEAN_BAR_EVEN` (56 per arm). At 80/20 they projected past the stop.
- `VERDICT_ELSEWHERE`: five pairs whose arrivals here cannot reach a bar name the comparison that
  reads them instead, and the summary lists them as "read elsewhere". These are deliberate-break and
  runtime-ac at closer:salvage (their closer:repair bars), codemod-campaign at opener:start (its
  campaign trial), and testgen-lane at both hooks (its own testgen runs).
- The deliberate-break owner bar now stops on 2027-06-30. No result had been read before the move.
- closer:pre-merge is unbound (`NO_BINDING`). Its check was retired on 2026-12-16, and its
  CONSULT_SITES entry stays.

Owner decisions on 2026-12-21, for the six pairs that still could not reach a bar (all data in
`lane_hooks.py`; no binding and no hook surface changed):
- `PER_CASE_BAR`: frontend-verifier (pooled over its three hooks) and epic-decomposition at
  opener:start have hold share 0 (`PER_CASE_PAIRS`), so every eligible target is invoked. Each case is
  read on its own, from 2026-12-21 to 2027-06-30. A frontend case is **caught** when a
  `frontend_verify.py` run on the target's own branch failed and a later run at a different head passed,
  within 7 days (`frontend_catch`). The bar is PASS at 2 or more caught of the first 6. An epic case is
  read on clean delivery, with PASS at 2 or more clean of the first 3. Both bars are judgment calls:
  each asks whether the capability does its job, not whether it gives an uplift. Their situations
  arrive at 0.25-1 a week, so a randomised bar projected to 2030-2033. epic-decomposition was not
  bound at closer:pr-final, because 0 of that point's 14 non-bot not-met targets failed on size or scope.
- `EVEN_SPLIT` adds live-keepalive-supervisor at closer:stall, and `PAIR_STOP` moves its stop and
  role-triage's to 2027-06-30. Both then reach their 56 per arm at 5 or more arrivals a week. The
  measure, the n and `CLEAN_FROM` are unchanged.

Owner decisions on 2026-12-23:
- **epic-decomposition is retired** (`capabilities.DECLARED_RETIREMENTS`) and unbound from opener:start,
  so its per-case bar is no longer read. Of 24 epic-sized issues in 90 days, 17 were coverage rounds and
  one came after 2026-12-06; all 13 the closer judged were met (670 of 874 others). A stalled PR still gets
  redirect-policy's `decompose` verdict (the smallest task first).
- **`STOP_NOTES`: stall-watcher and live-keepalive-supervisor are one test.** Both notes tell the next
  agent why the last run stopped: one reads a local run's log, the other a GitHub run's record. Through
  `SHARED_DRAW` a stalled PR draws once for both, so it carries every note it has or none. Both rows
  read one pooled bar (`_pooled_records`): each PR once, 56 judged a side on clean delivery, counted
  from `STOP_NOTES_EPOCH` (2026-12-26) and stopped on 2027-06-30. The hold's reader is
  `renewal_conditions.lane_verdict_bar`: PASS completes it, and NOT MET, or a bar still short at the
  stop, fails it, which retires the row when the hold says `on_fail: retire`. redirect-policy and
  redirect-plan keep their own draws.
- **A condition may name its own `stop` date** (`capabilities.condition_stop`, at most `MAX_HOLD_DAYS`
  ahead), and the hold then runs exactly to it. Holds used to end 90 days after their renewal, so a test
  decided to run to 2027-06-30 would have been timed out in March. A row that carries no expiry can be
  given one this way.

**Own-situation rows (2026-12-09).** Three of the 18 have no lane decision to sit at, so an arm could
never be drawn for them and `coverage` printed them `unbound` for good. `lane_hooks.OWN_SITUATION` is a
table (data: capability -> the reader of its own comparison), and such a row prints `own_situation`
with its counts. It counts as hooked once its comparison holds what its rule needs, and as wired while
its reader can read. `thompson-hybrid-routing`: router exploration draws per arm, read with
`exploration_review`'s own counter and window (120 days); hooked when epsilon-greedy and
thompson-hybrid each have at least one draw, else `no_draw:<arm>`. The `thompson-hybrid-routing`
row was retired by owner decision on 2026-12-22, when its offline replay missed its bar: exploration
draws are epsilon-greedy again, and `capabilities.DECLARED_RETIREMENTS` holds the numbers and the
restore steps. `docs-drift-fix-agent`: Maint 87's
repair chain in stranske/Workflows over the value-chain window (runs, issues filed with the script's
marker, with a linked PR, PR merged, closed by the merged PR), read from GitHub by
`value_chain_monitor.docs_drift_chain`, the same reader as its value-chain row; hooked at one filed
issue, else `no_run` or `no_issue_filed`. `adversarial-review`: its post-merge verdicts against later
ground truth, the value-chain row itself (`value_chain_monitor.chain_row`); about 8 calls a month would
need some 19 months for 30 per arm, so it gets no arm; hooked at one verdict whose target reached a
judged outcome, else `not_invoked` or `no_judged_outcome`. An unread source prints `unmeasured`, never
zero. The value-chain monitor also measures demand for two of them: docs-drift-fix-agent's situations
are Maint 87 runs (usable = repair issues filed, acted on = with a linked PR, outcome = merged, success =
closed by it) and thompson-hybrid-routing's are router exploration draws.

Latched-gate answers: (1) a retirement proposal is drained by the clock, a veto or a recovered uplift; a
retired status by the comparison, which keeps running; (2) both run while the status holds, because the
hold arm keeps collecting under `active` and the invoke arm under `retired`; (3) one population, this
hook's arm records joined to the lane outcome for the same targets; (4) every row prints both arms,
assigned and judged, and the decision, including `short: k of 30` and `none bound`; an unreadable outcome
is `unmeasured`, never zero.

**Wave 1 bindings (2026-12-06).** `repo-playbook` and `testgen-lane` join both hooks;
`cross-repo-coordination`, `codemod-campaign` and `epic-decomposition` (retired 2026-12-23) join `opener:start`. Each preparer
reads the issue's label or a specific textual signal (the lanes now pass title and labels with the body).
Applicability over the 227 local opener starts of the 30 days to 2026-12-06: repo-playbook 122,
cross-repo 33, testgen 15, epic 1, codemod 0. `repo-playbook` is applied by `dispatcher.delegate` to every
brief, so its hold arm appends `lane_hooks.PLAYBOOK_HOLD_MARKER` and the dispatcher leaves it out.
`frontend-verifier` joins all three hooks (2026-12-06): its preparer applies when the PR's paths or the
issue name a tsx, jsx, vue, svelte, html or css file (7 of the 227 local starts), and its block tells the
agent to serve the page and drive the named interactions with `frontend_verify.py`.

**A pre-PR hook reads no PR (2026-12-07).** For a day `cross-repo-coordination` and `codemod-campaign`
drew no arm at `opener:start`: the advisor took the `owner/repo#N` in the hook's text (the ISSUE) as a
PR and judged their PR-fact preconditions (`multi_repo_change`, `repeated_pattern`) from the hook's
one-line text and the issue's labels, so both were auto-declined at every start before their preparer
ran (`precondition_met: false` on every `opener:start` match; `epic-decomposition` declares no PR fact,
which is why it drew one). At a `PRE_PR_SURFACES` hook `advise` now reads no PR and evaluates no PR
fact, and the preparer alone decides. The codemod preparer also reads the shape the fleet's issues use
for one fix at many sites: a count of ten or more sites, alerts or files plus an "at/on/for each" task.
Over the 244 local starts of the 30 days to 2026-12-07: cross-repo 35, codemod 8 (the zizmor alert
series).

**role-triage at `opener:start` (2026-12-07): its scope verdict, not its ordering.** The hourly triage
role (`triage_shadow`, a router-chosen LLM over the opener's own open-issue population) judges each issue
work_now / defer / needs_scope / skip / monitor. Its ordering is consumed only behind
`ORCH_TRIAGE_CONSUME`, which stays off: over the 30 days to 2026-12-07 the opener was ordering-bound in 72
of 2,261 non-freeze rounds (3%), in bursts after batch filings, and deferred issues started a median 0.4 h
later. Its per-issue scope verdict had no consumer at all: the opener started all 32 issues it flagged
needs_scope or skip, and issues whose majority verdict was needs_scope ended not met 10 of 33 times against
25 of 148 for work_now. `lane_hooks.triage_scope_block` reads the role's latest verdict for the issue from
its own corpus (`triage_shadow.corpus_path`, within 7 days, no model call) and applies only when it flags
the issue; the invoke arm's brief asks the agent to settle the flagged point before changing code. 13 of
the 244 local starts in those 30 days had such a verdict. This consumes the role's judgment as an input to
a brief; selection (`router`) and the opener's ordering stay rails.

**deliberate-break-verifier restarted pre-merge (owner decision 2026-12-12, option A).** The verifier
(`local_verify.py`) ran automatically only after merge, in shadow, where nothing read its verdict, and the
hooks offered it as a paragraph repeating the deliberate-break task most issue bodies already carry. Now:
(1) `local_verify` returns `NOT_APPLICABLE` instead of `FAIL_HOLLOW` when the change touches no source
file (`local_verify.source_paths`; 20 of the 30 post-merge FAIL_HOLLOW PRs of Oct 17 - Dec 12), a verdict
`runtime_ac` maps to a non-blocking PASS with its reason. (2) closer-core's `guarded_merge` calls
`break_premerge.spawn` before merge_guard: one detached run per (PR, head) records the verdict on the exact
head against the pre-delivery code (`$ORCH_STATE_DIR/runtime-ac/premerge-break.jsonl`); the merge never
waits for it (`ORCH_BREAK_PREMERGE=0` stops new runs; at most 2 at a time, a stale lock drains). (3) At
`closer:repair` the preparer (`break_premerge.repair_block`) returns text only when the PR's verdict is
hollow, naming the hollow tests; otherwise no arm is drawn. PRs merged before the wiring are read from the
post-merge transcripts with the same source predicate. The `opener:start` binding was removed (no PR head
to check). The hook's comparison is split 50/50 (`HOLDBACK`), counted from `ARM_EPOCHS`, and judged by
`CAPABILITY_OUTCOME_READERS` = `break_premerge.rerun_outcome`: the same issue's next merge-time verdict,
re-run against the flagged delivery's base, is PASS with no hollow nodes. Pre-registered bar (`PREREGISTERED`):
the read fires when 42 are judged per arm, sized for power 0.8 to find +30 points; the verdict is a one-sided
exact Fisher p < .05 for invoke over hold, with no observed-effect threshold. The date is only a stop rule:
past 2027-04-30 the line prints `condition never arrived: K of 42`.

**Third hook: `closer:salvage` (2026-12-06).** When the strong judge's final call on a stalled PR is
`salvage`, `start_repair` sends an agent to reduce the PR to its finished part so that part merges and the
rest is filed. That dispatch skipped every hook until 2026-12-06; it now calls `at_decision` with this hook,
at the same place and with the same context as `closer:repair`. Bound: `runtime-ac-checks` and
`deliberate-break-verifier` (what merges is the kept part, which must pass the issue's commands and keep
tests that guard it), and `frontend-verifier`. Its success differs from a repair's, so it has its own reader,
`HOOK_OUTCOME_READERS["closer:salvage"] = salvage_outcome`, consulted before the lane's: `met` or
`followup` (the kept part merged) is a success, `parked` (it never reached green) a failure. On the
closer's rounds log to 2026-12-06: 88 salvaged issues, 28 met, 26 follow-up, 21 parked, 2 obsolete.

**Fourth hook: `closer:stall` (2026-12-07).** When an agent PR's head sits an hour with failing checks,
the closer rotates the agent (`pr-nudge`) and then continues the PR's branch with a local agent while the
judge keeps proceeding. That continuation brief said what is left, never why the work stopped. `start_repair`
now calls `at_decision("closer:stall", ...)` for a continuation of a stalled open PR (the continue template;
not a CI-edit send-back or a reopen), IN ADDITION to `closer:repair`, so the repair hook's population is
unchanged. The context adds `stall` (closer-core `stall_context`): the PR, the closer's attempt count and
prior agents, the last local attempt's log, the PR's labels, the agent the closer chose, and the PR's last
keepalive-state comment (one comments read, only for `agents:keepalive` PRs), plus `lane_stall`, the
closer's stall decision, which is the advisor's `stalled_worker` precondition here (the closer adds
`agent:auto`, none of the keepalive stall labels, so without it both redirect capabilities were declined at
the one point that exists for them). Bound, each with its own preparer: `stall-watcher` (the last local
attempt classified by `watch.classify_lane` from its log: state, root-cause hints, last lines; from the
second continuation on), `redirect-policy` (the recovery decision from that report and the closer's attempt
history, two stalls meaning decompose, and what it asks of the next agent), `redirect-plan` (the takeover
brief, built through `redirect_plan.takeover_brief` for the agent the closer chose, so a redirect names a
real worker and is applyable; collect and inspect get a brief too, since the closer's dispatch is the
application) and `live-keepalive-supervisor` (keepalive's own record on the PR: rounds, failures, tasks it
attempted, its last action, and the supervisor's post-escalation verdict; the closer's continuation is the
takeover it waits for, passed as `lane_takeover`). Scored by `HOOK_OUTCOME_READERS["closer:stall"] =
stall_outcome`: the stalled PR merged (`met` or `followup`) against `parked`; `obsolete` is unjudged. Demand,
30 days to 2026-12-07: 166 stalled PRs, 128 reached a continuation (298 dispatches), 65 a second one; 120
of the 128 carry keepalive's state marker, while keepalive's own needs-attention escalation reached 3, which
is why the supervisor was never eligible on its own cadence. Dispositions of the 128: 82 met, 22 follow-up,
11 parked, 2 obsolete, 11 open.

Three breaks between these four and a usable result were fixed with the hook: `redirect_policy.decide` read
an `escalated` report (keepalive's surrender, or a lane's takeover) through its default branch as `inspect`,
which no consumer applies, so every escalated PR the supervisor planned for ended `operator_inspect`; it now
reads redirect, or decompose after two stalls. `redirect_plan.plan_or_inspect` is the one fallback for a
redirect with no named worker (watch, the CLI; the CLI printed a traceback), and `takeover_brief` gives
collect and inspect a worker brief. The rail exercises for `redirect-plan` (arm b) and
`live-keepalive-supervisor` (arm a), red before, pass; a null `switch_agent` was already routed to a worker by
`roles.run_redirect_agent` (the 903-proposal finding of 2026-10-04 no longer holds there).

**`closer:judge` unbound, partitioned-review restarted at corpus surfaces (2026-12-12, owner decision).**
A 52-pair paired replay of past judged PRs found the single reader's notes changed the ruling in 3 of 52
pairs, net -1 (95% interval on the uplift -8..+5 points), and about 12 of the 19 gap cases were evidence or
post-merge gaps that no diff reader can close; the judge can also clone the merged tree itself. So
`SURFACE_BINDINGS["closer:judge"]` is `NO_BINDING`, the preparer and runner left `PREPARERS` and
`ARM_RUNNERS`, and `at_decision` answers a declared hook that binds nothing without an advisor call
(`lane_hooks.unbound_hook`): the judge reads exactly the cut diff it read before 2026-12-09. The hook name,
the cut and `judge_outcome` stay, because closer-core still calls the hook and the arms drawn from 12-09 to
12-12 are still scored. `partitioned_review.review_diff` stays in its module with no caller; reusing it at the
judge (option B: answer the judge's own criteria for the beyond-cut files) needs a seeded-defect replay
first. The capability restarts in the shape with positive live evidence (2026-08-26, 08-30, 09-02): an
assertion corpus read by two readers of different providers per part (`--overlap 2 --witness-agents`) with
an adjudicator, at `repo-audit:phase-3` (a session runs it and scores it with `partitioned_review.py
score-trial`) and at a new surface, `research-program:review`: the research driver hands each accepted
D4-verify-merged table to `partitioned_review.py research-trial`, which consults the surface, builds the corpus
from the table's PRs (never its verdicts), runs the review and scores it. The research command requires
two witnesses from distinct router providers and an available adjudicator before dispatch. Each D4
witness and adjudicator runs with the review write boundary in a fresh scratch workspace, with the
research program and trial state protected. The driver stages PR diffs, the contract (source issue text,
or the PR's own body), and every file the diff adds or modifies AS IT IS AT THE PR'S MERGE COMMIT
(`files/<path>`) as local evidence before dispatch. Missing evidence or unavailable confinement leaves
the corpus `unstaged`. In phase 3,
select the same panel shape and pass the lead file to `prepare --lead` before witness work. Pass the
same `--plan` and `--lead` to `score-trial`, along with `--repository owner/repo` and the audit checkout.
The scorer verifies the lead file digest against the plan that produced the synthesis. Trial PRC-1
(2026-12-12) ended FAIL on its first scored corpus (2026-12-13, D4-verify-merged-2026-12-10T02: `b` 2, `c` 0,
2 "fabricated" citations), and that record stays as written. Both "fabrications" on Workflows#5838 were pr.diff
line numbers placed under repository paths: the readers had only `pr.diff` while the corpus told them to cite
lines "as it stands on the default branch", and the scorer checked the tip, a harness coordinate defect. The
owner redirected to **trial PRC-2** (2026-12-15), the same bar under one citation coordinate system defined
once in `partitioned_review.py`: readers are told `D4_CITATION_RULE` (cite `<path>:<line>` or
`<path>:<a>-<b>` in the staged merge-commit file), and the scorer checks with `staged_lines` over the manifest
staging wrote from the same bytes (`staged.json` beside the plan). A citation to a path not staged for THAT
item, or a range running past its file, is fabricated; a ref to an evidence file itself (`pr.diff`,
`issue.json`, `pr.json`) is not a repository citation. A repo-audit corpus keeps its checkout as its
coordinates (`file_tip_lines`). PRC-2 excludes the corpus whose result is known, by identity and artifact
stem, and its 20 items from the discordance stream. PRC-2 ended FAIL (2026-12-17, `b` 8, `c` 9, 4 of
13 corpora scored) on one citation by its adjudicator, `tests/baseline/issue.json` on
Portable-Alpha-Extension-Model#2408: the item's evidence file under a repository folder, a path that does not
exist; the adjudicator had the rule and the scorer applied it as registered. The owner redirected to **trial
PRC-3** (2026-12-17), the same bar and coordinates with three changes: (1) the review checks its own
citations before scoring (`recheck_citations`): every citation the scorer checks (`citation_sites`) goes
through the same check (`citation_verdict`), an invalid one goes back once to the agent that wrote it, and an
item still citing an invalid path is unresolved, never review-confirmed, so for D4 corpora a fabricated
citation cannot survive synthesis and the row reports `citations_invalid_first_pass`, `citations_corrected`
and `citations_unresolved`; (2) readers and the adjudicator get the lead's evidence standard
(`D4_EVIDENCE_STANDARD`, the D4 brief's rule that a required deliberate-break demonstration absent from the
evidence is a finding: 5 of PRC-2's 9 `c` items were that) and the PR's own body (`pr.json`, a claim) beside
the contract; (3) `muse` is no seat of the review (`TRIAL_EXCLUDED_BACKENDS`: 0 of 5 PRC-2 roles completed).
PRC-2's four scored corpora and their 80 items join the known results. The current trial (`TRIAL_ID`)
compares the review with the lead's sealed disposition item by item. A DISCORDANT item is a direct disagreement: `b`, a defect the
review confirms (both witnesses, or the adjudicator upholds it; at least one path citation, and all witness and
adjudicator path citations valid in the readers' coordinates) that the lead did not mark; `c`, a defect the lead marked that both witnesses disposed satisfied. An
item the review left unresolved is not discordant. Pre-registered before any result (revised the same day
to the owner's rule: a significance bar with power of at least 0.8, read at a criterion, never by date):
one-sided exact sign test at alpha .05 over the first 28 discordant items, PASS at `b` >= 19 (power
.86 at P(b) = .75, a judgment). Scored batches follow ledger order and use the assertion keys committed
by their plans to order items within each batch. D4 discordances count once per canonical repository and
PR across overlapping batches. Audit discordances count once per repository and assertion. Exact
curtailment decides earlier once the end is certain. A fabricated citation that survives synthesis on a
review-confirmed item fails at once. 2027-02-28 is only a stop rule that prints
`condition never arrived: K of 28`. `partitioned_review.py trial-status` prints the pass number, and
`lane_hooks.OWN_SITUATION` reads it as partitioned-review's own situation. Both reads leave terminal state
untouched. The scoring commands persist the first terminal verdict under `trial.lock`. Incomplete
synthesis remains eligible for retry, and `research-trial` spends nothing once the verdict exists. Each
trial's terminal verdict has its own file (`trial_terminal_path(trial)`; PRC-1 keeps
`corpus-trial-terminal.json`, later trials write `corpus-trial-terminal-<TRIAL_ID>.json`): with one shared file the
first-verdict-only guard would have refused every later trial's verdict. Latched-gate answers: (1) the verdict is terminal by design and a new `TRIAL_ID`
reopens it, in a file of its own that no earlier verdict occupies; the run lock is an `flock` the OS releases at exit; (2) qualifying corpora keep arriving while
the trial is pending (24 archived D4 tables held 20 or more PRs; the daily tables since 12-11 hold 1 to 11,
so PRC-3 is fed the 20 qualifying tables no earlier trial scored, by hand), and no earlier trial's FAIL file is
read by a later one; (3) one population, the
items of the corpora the trial scored, less the excluded known ones; (4) `trial-status` prints `PRC-3: discordant K of 28` with `b`, `c`,
fabricated and corpora counted, and `pending` at zero, never a verdict.

**PRC-4: the review as a SECOND reader (2026-12-19, owner decision "Test as second reader").** PRC-1..3
tested the review as a replacement for the D4 verifier, so a lead-only defect (`c`) counted against it,
and PRC-3 ended FAIL on `c` 11 against `b` 15. PRC-4 asks the question they never measured: run beside the
lead, are the review's review-only findings (`b`) REAL? The review is PRC-3's, unchanged
(`discordance_status` still prints the comparison with the lead, and decides nothing). Its population
(`second_reader_population`) is PRC-3's 15 `b` items (`SECOND_READER_FIRST_SAMPLE`) and then PRC-4's own,
one unit per canonical repo#PR, research-program D4 corpora only (an audit assertion is no merged PR, so no
truth source reads it). PRC-3's six scored corpora and their 117 items join the known results. Each unit is
decided by two checks the system already runs, never by a reader (`second_reader_truth`): T1, the Brain's
`broke_later` rule (`durability_sweep._fix_followup_status`: a fix PR merged within 30 days that states it
repairs the item, or closes the same issue and changes lines it wrote); T2, for a finding that names a
missing deliberate-break demonstration (`SECOND_READER_BREAK`, read in its `absence_gate` evidence or
recommended action), `break_premerge.record` on the item's PR head into the trial's own store
(`prc4-break.jsonl`), read against the finding (`finding_hollow`: when the issue names the break, only a
hollow node the issue names, or FAIL_HOLLOW, contradicts the work; a pre-existing test in the same file
does not). A unit is final only once its 30-day window has closed, so REAL and NOT_REAL are read on one
clock (`unit_truth`); truth rows carry the rule they were decided under and an earlier rule's rows are
decided again. Pre-registered (the owner's pending-readings file, section PRC-4): the first 20 final
determined units in population order; PASS at REAL >= 15 (one-sided binomial against .5, alpha .021, power
.80 at .8) and at least one REAL per 20 PRs reviewed; FAIL once NOT_REAL > 5; REDIRECT (no verdict) once 10
could not be decided. Every scoring command (`research-trial`, `score-trial`, `second-reader-truth`) runs
the truth pass under `trial.lock` and latches the first PASS or FAIL in `corpus-trial-terminal-PRC-4.json`.
Latched-gate answers: (1) a PENDING unit clears when its window closes and the next scoring call decides
it, and the research driver makes one for every accepted D4 table; (2) that pass runs while the trial is
pending and stops only at a latched verdict; (3) one population, `second_reader_population`, read by the
truth pass, `trial-status` and the value-chain row; (4) at zero `trial-status` prints `PRC-4: review-only
findings judged 0 of 20 (real 0, not real 0; ...); undetermined 0, pending 0; ...; verdict: pending`.

**PRC-4 ended FAIL and the D4 surface was UNBOUND (2026-12-19, owner decision).** The first sample decided
it: of 8 final truths 2 were REAL and 6 NOT_REAL (bar: 15 REAL of 20; FAIL once NOT_REAL > 5), latched in
`corpus-trial-terminal-PRC-4.json`. 11 of the 15 findings were evidence missing from the PR record (no
deliberate-break demonstration shown, no CI output), not defects in the code, and the change's own tests
caught the break in 4 of the 6 not-real ones. `capability_advisor.SURFACE_BINDINGS["research-program:review"]`
now holds `NO_BINDING` with that reason; its CONSULT_SITES entry stays (research_trial still consults, and is
offered nothing), and the research driver's hook defaults off (`RP_CORPUS_TRIAL` must be `1`).
partitioned-review stays bound at `repo-audit:phase-3`. That declared binding is the ONE record the value-chain
row reads (`value_chain_monitor._research_review_bound`): while it is absent, D4 units leave the demand, the
research surface's trial rows leave every step and the acted_on index, and they print once beneath the row as
all-time history (`history research-program:review (unbound 2026-12-19 after PRC-4 FAILED): ...; not counted in
the row`), as the closer:judge arms do. Re-binding is the one data edit that restores the surface and its row.

**PRC-5: the last trial, on repo-audit phase-3 lists (2026-12-19, owner decision "Unbind tables, test on
audits").** `TRIAL_ID` is PRC-5; the D4 machinery (`research_trial`, the truth pass, their rows and terminal)
answers to `SECOND_READER_TRIAL` = PRC-4, so the decided D4 trial spends nothing and its record stands. PRC-5
keeps PRC-4's unit and bar on the capability's other situation, a phase-3 candidate list of 20 or more
disposed against one tip. Demand measured at registration from the records: 63 audit reports in
`Code/Audits/`, 2 with 20 or more kept findings (both August), 0 of the 16 since 2026-09-20 (kept findings are
a lower bound on candidates). Arrival is therefore the first weakness, so `AUDIT_TRIAL_STOP` (2027-03-31)
decides a missing or short pool: no qualifying list is RETIRE, fewer than 20 final units are decided by the
exact one-sided test at the n judged, and the owner's rule retires the capability on a FAIL or a RETIRE.
`audit_arrival` (the research driver's call on every accepted D-audit round, `audit-arrival`) records the
round's `Phase 3 candidates: N` (`PHASE3_CANDIDATES`, the one parser, which the value-chain row reads too)
and at N of 20 or more seals the round's `<OUT stem>-phase3.json` by digest before any review exists; rows
that qualify without a usable file are counted (`no candidate file`) so a brief the executor ignores shows.
Arrival rows are situations, never reviews that ran (`CORPUS_NOT_OFFERED_STATUSES`). The review run, the
filing of review-only findings and their truth pass (REAL: closed within 30 days through a merged PR whose
deliberate-break check is PASS; NOT_REAL: closed with no merged PR as not planned or already satisfied) are
built when `trial-status` first shows `awaiting review`, since a sealed list is reviewed at its recorded tip
without contamination. Latched-gate answers: (1) an arrival drains when its review runs; (2) arrivals are
recorded while the trial is pending, by the driver; (3) one population (the PRC-5 rows) read by
`trial-status`, the lane hook and the value-chain row; (4) at zero `trial-status` prints `audit rounds seen 0
(qualifying 0: ...)`, and after the stop date with no arrival it prints `verdict: RETIRE`.

**partitioned-review's value-chain row reads the corpus situation (2026-12-12).** Until this date the row
counted the closer's judge journal, where the unbound hook would read zero demand and the weekly switch
review would take that for "no demand" (ADDING_CAPABILITIES Part 3, A1).
`value_chain_monitor._corpus_review_population` counts demand from what the LEADS disposed, whether or not
the review ran: research-program `D4-verify-merged` units done in the program's queue whose table parses to
20 or more PRs (`partitioned_review.d4_items`, the trial's own parser), and `D-audit` rounds whose artifact
states `Phase 3 candidates: N` with N of 20 or more. The D-audit brief asks for that line from 2026-12-12;
an earlier round, or one that omits it, is printed as unknown (`at least; K audit rounds state no phase-3
candidate count`), and a zero beside unknowns is unmeasured, never `no_situation`. A corpus the trial record
holds (an interactive phase-3 run) is a situation too. The rest of the chain is the current trial's record
(`TRIAL_ID`, PRC-3 from 2026-12-17; earlier trials' rows stay in the file) in corpus
units: offered (a row past the advisor), invoked (the review ran), usable (every partition and adjudication
complete), acted on (the corpus put a discordant item into the trial's pool; no production consumer acts on the
review yet, the trial is its consumer), success (a lead-missed defect, `b`). Since PRC-4 (2026-12-19) the
scored steps read the second reader's population instead: acted on, the corpus put a review-only finding into
it; outcome, one of those findings has a final truth; success, one is REAL (T1 or T2 above). A `b` alone is no
longer success: PRC-3's 15 included findings no repair or check confirms. Audit corpora stop at usable. `acted_on_index` reads the same
chain (`corpus_review_acted`). An unread queue or trial record prints `unmeasured`. Since 2026-12-16 offered,
invoked and usable read every trial's rows (`trial_rows(..., trial=None)`), and acted on and success the
current trial's only: PRC-2 (#1869) had dropped the review PRC-1 ran and completed on 2026-12-13, and
the row fell back to `not_offered`. `trial-status` still reads the current trial alone.

**Fifth hook: `closer:judge` (2026-12-08, owner decision "Activate, capped"; unbound 2026-12-12, above).** The closer's judge reads a
PR's diff cut at 30,000 characters (closer-core `GitHub.pr_diff`), so on a large PR it rules blind past the
cut: 151 of 482 merged fleet PRs in the 30 days to 2026-12-08 were larger, about 25 a month reach the judge.
`Round.ask_judge` now reads the whole diff once and, only when it is over the cut and the call is not a
CI-edit approval, calls `at_decision("closer:judge", ...)` with the repair context plus `judge_diff` (the
whole diff), `judge_diff_cut` and `criteria`. The call is inert until the deployed `lane_hooks` has
`CLOSER_JUDGE_HOOK` (closer-core returns `{}` with no advisor call), so the two sides can land in either
order. Bound: `partitioned-review`. Its preparer (`judge_partition_applies`) only decides applicability
(over the cut, `ORCH_PARTITIONED_REVIEW_DISABLED` unset), for both arms; the model calls run after the draw
and on the invoke arm only, through `lane_hooks.ARM_RUNNERS`, a second table beside `PREPARERS` for a
capability whose effect costs model calls, so the hold arm costs nothing. The runner is
`partitioned_review.review_diff`: the whole diff cut into parts by `partition_corpus` (one group, packed in
order to the 24,000-character prompt limit), at most 10 parts, files ordered product code, then tests, then
generated or data files, and whatever is left out is named in the notes and counted (`capped`,
`dropped_files`); the router picks a non-reserve reviewer that can enforce a write boundary. Each part
uses its own scratch directory on the cheap tier through `dispatcher.offload`, with the filesystem
protected by Seatbelt outside that directory or by Codex read-only mode. The runner dispatches 5 at a time,
180 s each and 360 s for the whole reading (`request_deadline_mono`, no network retries).
If no confined reviewer is available, the judge proceeds with the cut diff. Fail-closed like
`synthesize_results`: one part that fails or answers outside the
shape fails the whole reading, the runner returns no text, `at_decision` lists it in `run_failed`, and the
judge reads exactly the cut diff; the arm stays as drawn (intention to treat). On success the notes go after
the cut diff, so invoke differs from hold only by the notes. closer-core puts the arms and the reading's
result (status, parts, capped, seconds, error) on the round item as `judge_hook`. Scored by the closer's own
disposition (`OUTCOME_READERS["closer"]`, met against follow-up or parked), as `closer:repair` is; a met-rate
uplift could also mean a more lenient judge, which the Brain's later durability label is the check on.
Whether the judge would have ruled differently on the cut diff alone is not recorded: it would need a second
judge call per PR. The live adjudicator's retro trial lost 33 of 100 cases to an oversized prompt. That was
duplication, not size (2026-12-09): certify maps every criterion to every changed path, so each file's bytes
were copied once per criterion. `adjudicator_retro._bound_qualified_prompt` now carries those copies as
`bytes_ref` and, only with a complete diff patch, drops derivable before/after bytes (sha256 kept, recorded in
`qualification.prompt_bounding`). `review_diff` was not used there: it replaces immutable bytes with
cheap-tier summaries, which the collected case's evidence contract does not admit.
The live adjudicator's truth label is acceptance-primary since 2026-12-10 (`adjudicator_live.refresh_truth`):
the first executed runtime-AC post-merge recheck at the merged commit (`durability_sweep._post_merge_rechecks`)
decides; without one, a stated later repair or the scaffold rule is FAIL, and a merge that is only durable is not
graded, because durability cannot see unmet acceptance criteria. Durability stays beside it as
`durability_truth`; `ORCH_ADJUDICATOR_TRUTH=durability` restores the old label. Since the owner's decision of
2026-12-10 a FAIL counts only when it was visible at merge time (`truth_mode` `visible`, the default): a
runtime-AC FAIL right after the merge, the scaffold rule, or a broke_later merge whose stated repair changes
lines the merge wrote (`resolve_fail_visibility`: `git blame` at the repair's parent over the lines it changes,
attributed to the merge's own commits). Other durability FAILs are not graded and are counted as
`fail_not_visible` / `fail_visibility_unknown`; `ORCH_ADJUDICATOR_TRUTH=acceptance` counts them all again. Since the
owner's decision of 2026-12-11 the default is `named` (`resolve_fail_named`): a FAIL is graded only when the blocker
named it, either because the stated repair PR restates one of its substantive concern bullets (IDF-weighted overlap
of at least `RESTATEMENT_THRESHOLD` over the pool's repair texts, UNKNOWN below `MIN_IDF_CORPUS` texts) or because a
failing runtime-AC post-merge check runs a `tests/...py` file the blocker names. Unnamed FAILs are counted as
`fail_not_named`, unreadable ones as `fail_named_unknown`; `ORCH_ADJUDICATOR_TRUTH=visible` restores the previous
label. The role prompt carries two decision rules with it (`roles.ADJUDICATOR_DEFECT_RULES`): a named concrete
defect the source does not show absent is upheld, and a check that failed on the evaluated commit is upheld unless
the evidence shows it unrelated to the change. Live packets also carry the
run-time evidence criteria ask for (passing test-job log tails, pre-merge runtime-AC gate runs, the review state)
and `evidence_limits`, which tell the role that an absent agent-local transcript is not by itself an evidence gap
(`ORCH_ADJUDICATOR_RUN_TIME_EVIDENCE=0` turns this off). The role contract and the hooks are unchanged; the
diagram is unchanged. Certification reads criteria outside a quoted `<details>` issue block first and joins
indented continuation lines. A PR that states no criteria takes those of the one issue it closes, appended
under a marker so the certifier re-reads the same text. A clipped patch is left out, never a source, when the
complete before and after sources would not otherwise fit. The passing-log picker ranks test-runner jobs and
skips jobs that run no tests. Live certification has its own 3 MiB prompt bound (`LIVE_PROMPT_BYTE_LIMIT`),
because `dispatcher.offload` now passes any prompt over `ARGV_PROMPT_LIMIT_BYTES` (128 KiB) by stdin
(`prompt_transport`: codex reads `codex exec -`, gemini its stream-json input) and refuses before launch an
agent that has only argv, so the role's backend fallback moves on. A one-line lead-in ending in ":" between
criteria groups labels the next group, and a non-UTF-8 blob is bound by its hash under a clipped patch too.

**Sixth hook: `closer:pre-merge` (2026-12-12, owner decision "pre-merge", runtime-ac-checks restart).**
Before closer-core merges a PR (or a repair PR), `Round.premerge_gate` asks
`runtime_ac_gate.premerge_status` for the EXACT head about to merge. For an issue that names an
executable check, the first ask spawns one detached `runtime_ac_gate.py --premerge-run` (a disposable
exact-head checkout, the shadow spec, the repository venv); the merge defers until the record is final, the
run is `lost` (dead, or 30 minutes old), or the closer's `runtime_ac_premerge_max_wait_s` passes (default
45 minutes, then it merges without the check and says so). Only a `confirmed` failure (an assertion
failure, reproduced on a second run, in a test CI does not collect) calls `at_decision("closer:pre-merge")`;
its preparer is hook-specific (`lane_hooks.HOOK_PREPARERS`), so runtime-ac-checks still names the
issue's commands at `closer:repair`. The invoke arm writes a `merge_refused` "runtime-AC pre-merge hold",
which the closer's refusal path takes straight to the judge and a repair on the PR's branch, with the
failing output in the brief; the hold arm merges as before. Both arms wait for the same check, so the delay
does not differ between them. `premerge_outcome` scores the issue delivered (met, no post-merge FAIL
reproduced on main's tip, no not-met disposition within 14 days). The arrival line
(`runtime_ac_gate.py --premerge-report`: confirmed merge-head failures of merge heads checked, and the
merge delay added) is what the arm waits on. Kill switches: `ORCH_RUNTIME_AC_PREMERGE=0` here,
`runtime_ac_premerge_max_wait_s: 0` in closer-core's config; closer-core is inert until the mirror has
`premerge_status` and `CLOSER_PRE_MERGE_HOOK`.
**Non-blocking since 2026-12-15 (owner decision).** The replay design check measured how often an issue's
named checks fail on the head that merges: live 0 of 19, shadow-gate heads where a check ran 2 of 43, the
replay trial's controls 3 of 99. That is at most about 3%, while every population merge waited a median 14
minutes (p90 28). closer-core's `runtime_ac_premerge_blocking` (default `false`) now starts the run and keeps
its record, but merges at once and draws no `closer:pre-merge` arm. A failure is caught after the merge by
the post-merge recheck. With no draws the pre-registered reading stays short and prints "condition never
arrived" at its stop. `runtime_ac_premerge_blocking: true` restores the waiting and holding design above, and
the trial resumes with it. A wide control sweep over past merge heads (`replay_trial.py`, kind `premerge`)
measures the base rate exactly.

**Retired 2026-12-16 (owner decision).** The sweep and the smallest full test settled the base rate. Named
pytest checks failed on at most 1 of 1,143 runnable past merge heads: CI had passed the same tests on 21 of
the 22 heads the sweep first counted, so those failures are not evidence against the merged code. Most
carry an environment signature (a console script missing from the shared replay environment, live machine
state, the host timezone); the rest were not separated from intermittent tests. The acceptance
commands CI does not run (about 40 of 1,575 issues in 90 days) passed on all 24 runnable closing merge
commits. CI already runs the named checks on every head, so the hold arm carries the treatment.
closer-core's `config.json` sets `runtime_ac_premerge_max_wait_s = 0`, the existing kill switch: `premerge()`
is no longer called and no `closer:pre-merge` record starts. Removing that key restores the non-blocking run,
provided Orchestrator's own kill switch `ORCH_RUNTIME_AC_PREMERGE` is not `0` in the gate's environment
(with it at `0`, `premerge_status` answers `off`); unset or change it too if it is.
The shadow gate and the `closer:repair` trial are separate and continue.

**Where the next hook belongs (`lane_hooks.failure_gaps`, FYI).** The same weekly section lists closer
decision points whose issues end not met above the lane's baseline over 30 days, from closer-core's
`rounds.jsonl` and the disposition reader above (`lane_hooks.py gaps` prints it by hand). pattern_miner
cannot answer this: its contract needs research-subject identity that lane records do not carry (0 of
4,933 events accepted). It is a demand signal, not a cause: work that reaches a repair was already
struggling. Three corrections keep it honest: rows count distinct issues and print the share of their
failing issues already in rows above (never sum them); a row needs 20 judged issues and a rate 2
standard errors above baseline, and ranks by failures in excess of baseline; states, waits, errors, holds
and the outcome-recording `followup` are not decision points, and infra reasons (API allowance, machine
load, hold labels, time budget, provisioning) are dropped. Bound points are shown with their capability,
not hidden. First live run (2026-11-29): baseline 27% of 500; `closer:repair` 37% of 270 (bound);
`closer:pr-final` 64% of 66, every failing issue already a failing repair; `closer:pr-nudge` 36% of 150.
Expiry: removed on 2026-12-27 unless a new `<lane>:<decision>` binding cites it; the header prints that
date. An empty list prints `no closer decision point fails above baseline`; an unreadable log, `unmeasured`.

**Findability is the ninth admission requirement (2026-08-23), because the eight before it make a
capability invocable and observable and none of them makes it findable.** 37 of 43 capabilities had
no usefulness evidence and 22 of those were bound to no surface, so nothing could offer them and no
amount of running could produce evidence for them — every one had passed admission, and the rule
against it existed as prose in the document that argues prose does not survive the next session.
`capability_admission.req_findable` consumes `capability_advisor.surfaces_binding` (the inverse of
`binding_for`, so ONE resolver) and `consulting_surfaces()`, and it distinguishes `bound_nowhere` from
`bound_to_unconsulted_surface` because the fixes differ: declare a surface, versus bind a consulted
one or make the surface consult. A capability a rail invokes UNCONDITIONALLY rather than offers is
NOT exempt (it was, as `findability_category: no_surface`, until 2026-09-02): it declares
`exercise_bound` in `capabilities.KNOWN_DECLARATIONS` / `KNOWN_GATES` and is bound on exactly one
`rail-exercise:<phase>` surface, where the binding reason is a read-only or dry-run EXERCISE of the
rail's own code against a fixture or its own artifact, scored by a pre-committed check. The live path
stays with the rail; what becomes possible is a consult that can trigger it and a verdict that can
land — the exemption had made both impossible for fifteen rows.

Two things it deliberately does **not** decide, named rather than omitted. A surface that invokes the
entrypoint DIRECTLY without surface attribution: the `orchestrate` skill already runs `capacity.py`
while `windowed-capacity-policy`'s heartbeat sits behind `ORCH_CAPABILITY_HEARTBEATS`, which only a
live tick sets, so the capability is used and entirely uncredited.
`capability_activation_audit.heartbeat_reachable` answers a different question — it calls that row
`reachable` via `orchestrate.sh (CLI)`, because it asks whether *some* driver reaches the heartbeat,
not whether *this surface's* invocation is attributed to the surface — and deciding it needs the
surface's own prompt, which lives outside this repository. And a surface that is NAMED but never
ENTERED: only trial records can show that, never a table of files. `repo-audit:fix` was the worked
example — listed by the skill and reached by no audit run, since an audit ends at phase 5 and hands
implementation to the lanes — and on 2026-08-25 three independent implementation runs entered it nine
times with filed issues and commit targets, which is exactly the evidence a table of files could
never have produced. Its bound set grew by the two instruments those runs actually used
(`deliberate-break-verifier`, `frontend-verifier`); the classifier's vocabulary was deliberately not
widened, because widening it to raise a hit rate corrupts the learned associations. Enforcement is per-requirement dated (`REQUIREMENT_ENFORCED_FROM`) so the 43 pre-existing rows
are reported as drainable debt instead of failing the suite; the report prints the debt, its causes,
the surfaces that strand a binding, and the drainable count beside it.

**And a fourth input, orthogonal to all three: the per-repo contraindication.** The three layers above
rank a capability by how well it fits the SURFACE. None of them can say *this tool does not work
against this particular repository* — a fact that lives in the repo's own record, not in the ledger.
A real audit run was offered `frontend-verifier` and `repo-playbook` in the same response for a repo
whose audit history says `frontend_verify.py` snapshots its Streamlit SPA before the websocket render
completes; the two bound capabilities contradicted each other and the reconciliation existed only in
the auditor's head. `repo_knowledge`'s `contraindications` section now carries `{capability, reason,
instead, evidence}` per repo, and `capability_advisor.advise(repository=…)` annotates matching
candidates on both answer paths — the classified one and the classification-miss one a free-text
consult actually lands on. It follows the same two rules as binding: it **annotates, never removes**
(a concealed candidate can never earn the evidence that would clear it), and it is **data, not prose**.
It is deliberately **repo-scoped rather than surface-scoped**: a demotion learned here would unbind
the capability for every other repo, which is the wrong granularity for "broken against this one app".

The writable repo-knowledge registry lives under the operational runtime
(`$ORCH_LOCAL_RUNTIME/experiments/repo_knowledge.json`, defaulting to
`~/.codex/orchestrator/experiments/repo_knowledge.json`); `ORCH_REPO_KNOWLEDGE_PATH` remains an
explicit override. Prompt construction can seed or migrate it during a read. That mutable state
must survive code-generation swaps without writing into the verified mirror. Existing misplaced
state requires exact-byte preservation and guarded reconciliation; changing the default does not
silently import or delete a historical generation's registry, and snapshot ownership/digests stay
enforced.

**And a fifth input, which is NOT that one: the capability's own declared PRECONDITION**
(`applies_to: self | audited_repo | both`, plus named one-time repo facts —
`capability_advisor.CAPABILITY_PRECONDITIONS`). The distinction matters and the two must not merge. A
*contraindication* is a **recorded, per-(repo, capability) human judgement** — "broken against THIS
app" — and it ranks last within its partition because a recorded judgement is high-confidence. A
*precondition* is an **intrinsic, per-capability declaration evaluated per consult** — "acts on the
Orchestrator's own runtime", "needs an observable surface at all" — and it only annotates.
`switch-review` is Orchestrator-scoped for *every* audited repo, so expressing it as a
contraindication would mean a hand-written note in all thirteen repo records: an N×M table nobody
maintains. And the `frontend-verifier`-on-`Workflows` false positive happened *because* no note
existed, so a mechanism that requires someone to have written one cannot catch the case where nobody
did.
Three audit rounds on 2026-08-23 hit the same defect from both sides. `frontend-verifier` was offered
to two repositories with no application UI, its binding reason conditional — "when observable surfaces
exist" — in prose nothing read; and `capability:reference-sync-hygiene-test-gate` was filtered out as
not-applicable during an audit *of sync hygiene*, because it is scoped to this tool's runtime while
the audit target was another repo. `repo-audit:dimension-8` was the clearest case: four well-chosen
capabilities whose concepts transferred and whose instruments did not — eleven declines across the
three rounds, all of that one shape.

**But the axis ANNOTATES and changes neither the set nor the order, and that restraint is the
finding.** On a third repository — one that does have a display surface — `frontend-verifier` was
ready on its first `--doctor` call and produced that audit's highest evidence-to-effort finding, one
the code-reading path had missed, moving its propensity off the floor onto real positive evidence.
Down-weighting the binding on the two negatives alone would have cost that finding. So the axis turns
"investigate this offer to discover it cannot apply" into "dismiss it in one line", and nothing else:
a selftest asserts the returned list is identical, in membership and order, with the axis populated
and emptied. `evaluate_precondition` also hands back `suggested_decline_kind: precondition_unmet` —
the kind `capability_propensity` marks NON-demotable — so the two halves cannot disagree.

Verdicts are three-valued. Undeclared, an unnamed repository, and a repo fact whose checkout was not
supplied are all **not evaluated**, never failures: collapsing them into False would silently
reclassify the catalogue, and collapsing them into True would restore the original defect. An
unevaluated precondition NAMES its missing input (`repo_path`), because a condition nothing can even
attempt to check is what this replaces. The repo-fact probes return the markers they matched, so a
verdict is evidence that can be argued with rather than a heuristic's bare boolean.

**But naming the missing input is a diagnosis, and a diagnosis is not an instruction.** The axis went
in with `unevaluated_because` saying *"'observable_surface' is a one-time repo fact and needs
`repo_path`, a checkout to look at"* — and the sole caller kept consulting with neither `repository`
nor `repo_path`, so `frontend-verifier` accumulated four decline records all reading *"the binding's
own precondition is never evaluated"* while the declaration, the probe and both parameters existed and
worked. That is this workspace's runtime rule one level down: a gate must report its **drainable**
quantity beside its blocking one. So `advise()` now returns `precondition.missing_inputs` — the consult
inputs that would turn UNEVALUATED into a verdict, derived from the declarations through one
`PRECONDITION_INPUT_FOR` table so the remedy cannot drift from what is actually read — and
`precondition.how_to_evaluate`, the re-ask in words, printed loudly rather than left under `--json`.
It goes **empty** once the inputs are supplied, because a remedy that prints when nothing is missing
is noise a reader learns to skip.

**The same defect had a second instance, and it was pure delivery: `HOW_TO_USE` was read by
`format_advice` alone.** Every real consult arrives through the `capability_advice` MCP tool and
receives the result **dict**, which carried `entrypoint`, `blocker` and `next_step` and never this — so
a caller was offered `adversarial-review` with `blocker: "matched but a gate blocked invocation"` and
no gate NAMED, went and read the ledger row, found `{kind: closer_gate, name: high_stakes_review}` and
declined it as *"a lane gate, not an audit dimension"* — while the table held the direct call that
answers exactly that. `_attach_how_to_use` stamps it onto every entry on both answer branches, and
`format_advice` now reads it **from the entry**, one lookup, because reading the table twice is how the
render and the answer came apart. The field is always present and `None` when unknown: "no guidance
recorded" and "this answer does not carry the field" must not look alike.

**And the SURFACE itself has a state, because an invented name answered the wrong question
(2026-08-25).** A run opened with `--surface 'audit-implementation-run'`, a name nothing declares.
`binding_for` returned `{}`, the free text did not classify, and the answer came back
`bound_count: 0`, `useful: false`, `capabilities: []` — which reads as *"the advisor has nothing for
issue-filing work"*. It has three capabilities for exactly that, at `file-agent-issue`. The caller
acted on the wrong sentence and recorded nothing at all. That is silent absence in the advisor
itself, the same class as a binding with no caller. `capability_advisor.surface_status` answers it
in four values — `unspecified` / `declared` / `inherited` / `unknown` — from `known_surfaces()`,
derived from the same tables `binding_for` resolves against so a list of valid names cannot drift
from the names that actually resolve. `inherited` exists so a legitimate phase of a known surface
(`repo-audit:phase-9`) is not called invented, and `unspecified` so a caller who passed no surface is
not told they made one up. Like every other axis here it **annotates and changes neither the set nor
the order** — a selftest pins the two candidate lists identical — and, being a diagnosis, it carries
its remedy: the closest declared surface names.

**And a `null` that is a table gap must not read as a rule.** The Counter_Risk audit (2026-08-24)
saw `how_to_use: null` on every capability whose precondition had failed and concluded the answer
*suppresses* guidance on a failed precondition. It does not — the stamping above is unconditional on
both branches. The correlation was a coincidence of populations: the five `applies_to='self'` rows
were among the **29 of 39 bound capabilities the table had no entry for at all**. Per-entry `null`
cannot distinguish those two readings, and the wrong one was the reasonable inference, so `advise()`
now returns `guidance = {offered, documented, undocumented}` and the render states the cause in
words. *`2 of 5 documented`* is a gap in a table; nothing about it suggests a mechanism to go
looking for.

**The note and the guidance answer different questions, so they are declared in different places.**
`precondition_note` ends *"the concept may transfer; the instrument does not"* — an invitation, and
until 2026-08-24 an invitation with nothing behind it. The same audit accepted it for `feature-scan`,
transferred the concept by hand, produced two dimension-6 findings with it, and had to **reconstruct
what the capability's question even was from its name**. So `CAPABILITY_PRECONDITIONS` carries a
third key, `concept`: the question the capability asks, in words that name no repository.
`evaluate_precondition` returns it as `transferable_concept` and `format_advice` prints it as
`ASK IT BY HAND:` directly under the note it completes.

Two disciplines keep the pair honest, both enforced by `_selftest_how_to_use`. It rides the **scope**
mismatch only — a `requires` failure means the repository has no observable surface at all, so there
is no question left to transfer and offering one would rebuild the empty-invitation defect facing the
other way. And every `applies_to: self` row must declare **both** a `concept` and a `HOW_TO_USE`
entry: the first is for the audit that must ask the question by hand, the second for the consult
where the instrument does apply, and neither substitutes for the other.

**And the boundary belongs in that field as much as the call does.** Six `offload` declines in one
window were one sentence repeated — the work had to be first-person (run the code and read exit codes,
re-run a guard with the break in place, hold a whole grep trace, drive a browser). That is neither a
scope judgement nor a defect in the dispatcher; it is offload's intrinsic boundary, and it was written
down nowhere a caller could see. A capability that cannot say what it **cannot** take gets
investigated and declined once per surface, forever. The counter-rule holds here too: the boundary is
stated in the offer, and the binding is not narrowed — narrowing on structural declines is the
demotion path, and demoting the fleet's most-used capability would silence what should be explained.

**And the binding is DATA, not prose, deliberately.** The recursive loop below must be able to change
what a surface reaches for without rewriting that surface's prompt. `CLAUDE.md` §1 makes the manual
mirror sync "the only circuit breaker between an agent's change and the dispatcher that dispatches
those agents"; a loop that edits lane prompts is a self-modifying dispatch path. A surface's prompt
says *consult your bound set*; the bound set is a table.

### The recursive loop (both halves built)

Selection should improve where it should have been chosen and was not. Three detectable signals,
strongest first:

1. **The surface did the capability's work by hand.** Measured, not hypothetical: the opener performed
   `deliberate-break-verifier`'s exact break-then-revert contract in 271 of 2,445 rounds while never
   invoking it — and that practice appears nowhere in its instructions, only in its rolling memory.
2. **Named but not triggered, and the round went badly.** The control arm of every propensity
   experiment is exactly this candidate set; `influence_edges.counterfactual` already carries the column.
3. **Post-hoc failure attribution.** A verifier follow-up exists because merged work missed its own
   criteria → `runtime-ac-checks` should have run.

Implemented in `capability_propensity`: `hand_work()` scores signal 1 against a surface's own
records, `missed_selection()` reports all three, `propose_bindings()` / `propose_demotions()` emit
the actions, and `record_promotion()` writes a `binding_promotion` event that `binding_for()` reads —
so the loop closes as a **data change**, with no prompt rewritten. `detect` runs it across every
surface whose records resolve on this machine; the tick calls it REPORT-ONLY (`--apply` exists and is
deliberately not passed, matching how `feature_scan` is wired).

Signal 3 is consumed, not recomputed: `capability_matcher_proposals.evaluate()` already scores
"should work have been ROUTED here" against the Brain's run history and reports 6 capabilities across
379 runs of matching work never invoked. It was itself a built-and-forgotten module — working report,
no caller, no ledger row. Note its limit: `runs` has no surface column (`runs.source` holds only
keepalive / orchestrator_local / orchestrator_remote), so run history says a capability is under-used
OVERALL and cannot say which surface passed it over. That is why signal 1 exists and why a promotion
is never derived from run history alone.

### A VERDICT HAS A PROVENANCE, and the number is meaningless without it

Layer 2's first real corpus was **12 verdicts, 11 useful, from three audits** — and every one was
**self-assessed by the agent that chose to use the capability**, with all three audits run by the
same model under near-identical instructions. That is selection bias on top of correlated arms, which
`CLAUDE.md` §2 forbids treating as independent evidence, so 11/12 is almost certainly optimistic and
must never be presented as though it were not.

So `capability_propensity.VERDICT_PROVENANCE` declares, once, where a verdict came from and what it
may weigh, and `propensity()` **weights by it** instead of counting every verdict equally:

| provenance | weight | what it is |
|---|---|---|
| `outcome_corroborated` | 1.0 | a **named** outcome corroborates it (survived review, issue filed, fix landed and held) |
| `defect_found` | 1.0 | it surfaced a defect and the record names the artifact proving it |
| `machine_observed` | 0.6 | computed by code from the capability's own artifacts (the tick's finding-set diff) — nobody's opinion |
| `self_reported` | 0.25 | the agent that chose the capability also graded it |

Four disciplines make that honest rather than decorative:

1. **Outcome-derived outranks self-reported**, inheriting §2's un-gameable-label rule from route
   weights. The two strong classes **require** `corroboration` naming the outcome and are refused
   without it — an unnamed corroboration would make the top weight self-certifying, which is
   green-CI-alone under a new name.
2. **Correlated arms are represented, not assumed away.** Verdicts are grouped by
   `(judge arm, provenance)` and each group totals **1.0** however many verdicts it holds — the same
   reciprocal `relearn_quality` already applies to research arms, now consumed from
   `research_subjects.reciprocal_evidence_weights` by both, so there is one scheme and not two. Three
   same-model self-reports are worth 0.25 effective observations, not three; a verdict with **no**
   judge identity joins the one `unattributed` arm rather than being assumed independent.
3. **Down-weighted, never banned — but never DEFAULTED to either (2026-08-25).** Self-assessment is
   the only signal most capabilities have, so excluding it would empty the dataset; the gate would
   starve its own drain. It must still be *chosen*. `provenance` was optional and defaulted to
   `self_reported`, so an omitted flag filed outcome-backed evidence at 0.25 — and because the write
   is **idempotent** on `(capability, experiment)`, that choice was **irreversible**: a second,
   better-labelled record does not upgrade the first and does not double-count it either, it is
   simply dropped (`recorded: false`, exit 0). There is no partial remedy — which is why the
   countermeasure had to be a refusal at write time rather than a correction afterwards, and why a
   late-arriving outcome cannot strengthen a verdict already filed. Two of three independent
   implementation runs on 2026-08-25 hit
   it, with this capability's own `HOW_TO_USE` entry warning about the default in prose the whole
   time. `record_usefulness` and the `useful` CLI now REFUSE an unstated provenance
   (`unstated_provenance_refusal`, derived from `VERDICT_PROVENANCE` so the tiers offered are the
   tiers accepted). The refusal writes nothing, which is what keeps the retry the trial's *first*
   observation — a gate that consumed the experiment id would be the deadlock rather than the fix.
4. **An outcome that arrives LATE can still correct the verdict (2026-08-25).** The refusal above
   fixed the *silent* half of the problem and left the structural half: because the write is
   idempotent, the tier chosen at trigger time was permanent, and `outcome_corroborated` is by
   construction knowable only *after* the outcome. So the 1.0 tier was reachable only by
   capabilities whose outcome is immediate — `deliberate-break-verifier` earned it eight times
   because a break→revert finishes inside the same run, while `adversarial-review`'s findings sat at
   0.25 with their fixes merged the same morning and no way to say so. Ranking on that mixture
   measures **how fast an outcome arrives**, not how useful the capability is: the measuring window
   (verdict time) and the draining window (outcome time) were different windows, which is the
   latched-gate shape §CLAUDE.md names. `record_late_outcome` gives outcomes their own append-only
   channel onto an existing trial. Four properties make it evidence rather than a dial, and the
   first is the one that matters most: it is **symmetric** — `refutes` lowers a capability's measured
   usefulness on exactly the terms `corroborates` raises it, because an upgrade-only channel is a
   monotonic inflation ratchet, the same hazard this document flags for binding promotion. It is
   never self-assessed (`late_outcome_provenances()` excludes the self-assessed tiers, derived from
   the table so the offer cannot drift from the acceptance), never cheaper than the direct path
   (`corroboration` naming the outcome is required for every tier and direction), and one per trial
   with a **named refusal** on a second attempt rather than a silent drop. The original verdict is
   never mutated: it keeps its provenance and timestamp in the event log and the attachment sits
   beside it, so the record always shows both what was believed at trigger time and what the outcome
   established. `report()` prints `late_outcomes_corroborating`, `late_outcomes_refuting` and
   `late_outcomes_orphaned` together, because a corroborating count climbing while the refuting
   count stays at zero is the signature of a ratchet rather than a measurement.

5. **A decline has THREE possible subjects, not two (2026-08-25).** `DECLINE_KINDS` carried
   `demotable` (the binding is wrong) and `repairable` (the capability is wrong). There was no way
   to say *the binding is right, the capability is right, and the offer was too thin to judge* — so
   that case landed in `wrong_match`, which is **demotable**, making a bad offer into evidence
   against a good binding. The measured scale: **21 of 39 bound capabilities declare nothing at
   all** — no `HOW_TO_USE` entry and no precondition — so their offer is only their own name.
   `offer_too_thin` is the new kind and `offer_improvable` the new axis, declared on every row so it
   can never be merely absent. `propose_offer_improvements()` reports both populations: the
   structural one (declares nothing) and the observed one (a caller said so).

6. **One re-offer, and it may echo only DECLARED FACTS.** A decline can be caused by an offer that
   omitted something the tables already hold. `record_reoffer` supplies exactly those facts and
   nothing else — it cannot compose, re-rank or re-argue, because "offer it again, harder" is a
   persuasion loop and this document forbids that shape for binding promotion for the same reason.
   With no undelivered fact it **refuses**, and that refusal is the productive one: it means the
   offer is as good as the tables allow, so the fix is the tables. Only `offer_too_thin`,
   `wrong_match` and `precondition_unmet` are re-offerable; the rest state a structural reason the
   caller was entitled to give, and their answer is a different **task**, which
   `capability_task_proposals` derives from the same table. **Conversion is DERIVED** from the
   ledger (an invocation at or after the re-offer converted it) rather than reported, so a caller
   cannot flatter the mechanism by omitting its failures, and `report()` prints
   `reoffers_converted` beside `reoffers_declined_again` — a conversion count rising alone is a
   ratchet, not a measurement.

7. **The two-round rule must not latch.** A demotable decline of a re-offerable kind does not count
   toward demotion until its round has happened and the caller declined again. Nobody is *obliged*
   to re-offer, so waiting forever would hold every `wrong_match` decline shut: `REOFFER_GRACE_DAYS`
   is the drain, and `surface_decline_counts` reports `held_for_reoffer` so the hold is a number on
   a page rather than a silence. Measured on arrival: 19 declines held at `repo-audit:fix` alone.

8. **Witness overlap turns adjudication on (2026-08-29).** A five-repo partitioned review carried a
   fabricated finding and `synthesize`'s adjudication returned `not_needed` — the partitioner gave
   every assertion exactly one witness, so the cross-partition machinery (which joins findings on
   `assertion_key`) had nothing to compare. `prepare --overlap N --witness-agents a,b` now emits N
   witness copies per partition: `item_id` suffixed (global uniqueness), `assertion_key` kept (the
   join), each witness carrying its own **distinct** agent — same-agent witnesses are refused
   because two runs of one model are one correlated arm wearing two ids. Agreeing witnesses
   corroborate; disagreeing ones conflict, which is the only mechanism that could have caught the
   fabrication.

9. **`status_shadow` is a decline kind of its own (2026-08-29).** `gated_off` was absorbing
   "status: shadow", a lifecycle *permission* — and no environment flag gates any `role-*`
   capability, so the task proposer prescribed gate-satisfying work for capabilities with no gate.
   Shadow gates *acting* on output, not producing it, so the kind's task shape is actionable: run
   it advisorily and score the advice. Not demotable, offer-improvable, and re-offerable — the
   echoable fact is the boundary line saying shadow permits advisory invocation, whose absence is
   what produced the measured declines.

   The read path is unchanged and still classifies an unlabelled pre-provenance row as
   `self_reported`, because that is what such a row honestly is: `PROVENANCE_DEFAULT` answers "how do
   I read silence", `PROVENANCE_UNSTATED` answers "may I write it", and sharing one constant is what
   made them look like one question.
4. **The reporting requirement is as load-bearing as the arithmetic.** `propensity()` returns the
   provenance mix, the independent-arm count, the self-reported share and the raw count beside the
   weighted one; `rank()` hands all of it to the **caller**; `report()` states the corpus mix in the
   headline. On the live ledger that headline reads *12 verdicts, 12 self_reported, 0
   outcome-derived, 0 capabilities with >1 judge arm* — and the three capabilities that had shown
   0.800 now show 0.556, which is what three correlated opinions are worth.

Two axes, never collapsed: `verdict_provenance` is *where it came from*; `verdict_kind` (e.g.
`observer_output_change`) is *which question was answered*. §2 forbids averaging across the kinds, so
a mixed-kind posterior is **flagged** on the row rather than silently blended.

**The counterfactual was already there, and nothing was added for it.**
`influence_edges.counterfactual` is the **delivery** counterfactual, keyed on `(capability, run)`,
and `capability_effectiveness` already computes `durable_rate(accepted)` against
`durable_rate(counterfactual)` from it — an advisory consult is not a run, so it cannot carry a
per-verdict comparison here. This module's counterfactual is `experiments()`'s control arm: the
candidates named for the exact same task and not triggered. `propensity()` now reports that arm
beside the posterior and never mixes it in.

### The REPAIR channel — the loop's third action

Promote and demote were the only two actions, so the loop **could not represent "this capability is
worth having and is broken."** The only available response to a broken capability was to stop
offering it, which silences the thing that should be fixed and loses a capability worth keeping.

**The live case.** `repo-playbook` sits at one useful and one not-useful verdict, and the
Fine-Art-Archive audit documented *why*: its useful content is gated behind
`task_type: implement/testgen/mechanical`, so a `review` consult receives 308 characters, one clause
of which is factually wrong — it tells auditors a repository's default branch is something it is not.
Demotion silences that. A repair proposal names it, with the words attached.

`capability_propensity.propose_repair` reads two inputs:

1. **`not_useful` verdicts, with their evidence carried forward.** That is the whole difference
   between a flag and a repair: *"0.5, one bad verdict"* is a number, *"308 characters, one clause
   factually wrong about the default branch"* is an action.
2. **Declines whose KIND indicates a defect** — `decline_kind_repairable`: `wrong_match` (the matcher
   may be wrong) and `precondition_unmet`. Explicitly **not** `no_landing_zone`: nobody's fault, the
   match was correct, the capability is working; proposing a repair there asserts a defect that does
   not exist. `scope_too_small` is also excluded, and for an arithmetic reason rather than a
   judgement — its fix is narrowing the *declaration*, which **is** the demotion path, and one
   decline must not argue for unbinding and rebuilding at once.

**`repairable` is a second property of the kind**, declared once beside `demotable` and read by one
lookup. They are independent questions, and the pair that proves it is `precondition_unmet`: **not
demotable, is repairable.** Before this channel existed it therefore had *no action at all* — 11 of
them on the live ledger, recorded and inert forever.

**Report-only, and it queues nothing for anyone** (`CLAUDE.md` §3). Proposals are a field in a report
the cadence step already writes: nothing waits on a human, nothing expires against a human, and no
human action can fall behind. Attention cost: 13 rows in an existing report, zero actions required,
expiring on their own with `WINDOW_DAYS` — **0 minutes/week**.

#### Latched-gate answers (a proposal set is a gate, so it owes all three)

1. **What decrements it?** `record_repair` — a named mechanism writing a durable marker with the fix
   and its artifact, after which a proposal counts only defect evidence **newer than that marker**.
   Not "time passes", not "someone notices". Window expiry is a *second* drain on the same
   `WINDOW_DAYS` constant. *The first draft had no marker at all: defect evidence stayed in the
   90-day window, so fixing the capability did not clear its proposal for three months. That is the
   latch, and asking question 1 — not testing — is what caught it.*
2. **Can that mechanism run while the gate is non-empty?** Yes, unconditionally. `record_repair`
   requires nothing a standing proposal forbids, and a proposal is report-only on both sides: it
   never withholds the capability from `rank()`, never lowers its propensity, never blocks a consult.
   The capability keeps being offered and keeps earning verdicts while the proposal stands.
3. **Does the measuring window equal the draining window?** Yes, by construction — `WINDOW_DAYS`,
   the one constant `usefulness()`, `propensity()` and `surface_decline_counts()` already share,
   bounds both the defect evidence counted and the repair markers that clear it.

Runtime rule: every proposal carries `defect_evidence_total` (measuring),
`defect_evidence_since_repair` (blocking) and `repairs_recorded` (drainable), and `report()` carries
`repairs_recorded` **even when the proposal list is empty** — an empty list cannot say whether
anything is accumulating, and "0 proposals, 0 repairs ever recorded" reads nothing like "0 proposals,
6 repairs recorded".

And the tie-break **fails toward motion**: ledger timestamps are second-granular, so the freshness
test is `>=`, not `>`. A defect recorded in the same second as a repair is unorderable and must
*re-open* the proposal (one report line) rather than vanish (the finding).

### Observer findings become agent issues (`instrument_findings.py`, 2026-12-13)

The two capability observers named broken rows and nothing acted on what they named: the activation
audit reported 1-6 unreachable rows on most days from 2026-11-02 to 2026-12-04, each for up to 26 days,
and the firing monitor's `regressed` and `retired_but_invoked` findings reached only the weekly report.
Both value-chain rows read `acted_on 0`. An observer's outcome is a repair it caused, so each finding
now enters the pipeline's existing work path instead of a report.

- **Rail, no role.** After each observer step, `orchestrate.sh` runs `instrument_findings.py reconcile
  --instrument <observer>`. Every finding in the artifact the step just wrote becomes ONE issue in this
  repository, keyed by a body marker (`<!-- instrument-finding:<observer>:<capability>:<kind> -->`),
  labelled `instrument-finding` and `priority:medium`, in the agent issue format. The opener lane
  starts it like any other issue. `overdue` alone is not filed; `regressed` is its persisted form.
- **The observer owns the issue.** It closes when the observer no longer reports the finding and
  reopens when a later run still does; `instrument-finding` is in
  `keepalive_supervisor.CLOSURE_HOLD_LABELS`, so closer-core never closes it as delivered by a PR that
  only mentions it (the goal-drift rule). An issue closed `not_planned` is left closed.
- **The record is the chain.** `$ORCH_STATE_DIR/instrument-findings.json` keeps, per finding, its
  issue, when the observer last reported it, when it cleared, and the merged PRs that reference the
  issue (timeline cross-references, merged after the issue opened). `value_chain_monitor` reads it for
  both observer rows: acted_on = findings with such a merged PR; outcome and success = acted-on
  findings the observer stopped reporting afterwards. A finding that cleared with no referencing PR
  is printed as cleared-unattributed and is never an act. Demand, invocation and
  usable are the findings its runs reported (none reads `no_situation`); rows judged is printed as context.
- **Latched-gate answers.** What drains the open set is this rail closing an issue on the first run
  that no longer reports the finding; nothing gates that; the measured and drained populations are the
  same artifact of the same run; drained, it prints `findings 0; open 0; closed N` (tested). A stale
  (over 2 days), unread or unmeasured artifact clears nothing and says so. The key space is bounded by
  the ledger, so the open set cannot grow without bound, and no cap is needed.
- **Human involvement: none.** Issues are agent work; the issue text forbids editing the observer,
  its tolerances, any lifecycle status or any `ORCH_*` default. Kill switch
  `ORCH_INSTRUMENT_FINDING_ISSUES=0`; rollback removes the reconcile lines from `orchestrate.sh`.
- **The value-chain monitor is the third instrument (2026-12-21, owner decision F5).** After the
  weekly switch review, `reconcile --instrument value-chain-monitor` reads `switch-review.json` and
  files one `inconsistent_chain` issue for every value-chain row that is `inconsistent` (owner decision
  2026-12-22, "file all"; before it, only the rows an improvement question waited on). The issue asks for the row's READER to
  count one unit from the capability's own record, and forbids loosening the consistency check. It
  closes when the row is consistent. An artifact without integrity verdicts, or without rows, clears
  nothing. An issue stays open while a column its finding compared is unread (Orchestrator#1954), until
  that column is read again or the repair's own PR closes the issue; the run prints `held_unread N`.
- **The route weights' publication is the fourth (2026-12-22, owner decision).** Every day
  `route_weights_export.py --publication-gap` reads the newest commit on `exports/route-weights` and
  one `publication_stale` issue is filed at 7 days, half the hosted consumer's 14-day limit. It reads
  GitHub and runs outside the export step, because the outage it is for (17 days from 2026-10-24) was
  that step crashing. It closes on the first run after a new publication.
- **The silence monitor asks the capability's own record first (2026-12-22, owner decision).** A row
  whose heartbeat is silent but whose own record is current (a recorded panel, a playbook injection,
  a research launch or, within a week of one, a tick that found no eligible issue, or the success stamp
  of the cadence step that carries it) is listed under `ran_unrecorded` instead of the findings (`capability_firing_monitor.own_run`). An unread record is
  unknown and leaves the finding.

### A FIND has a finder, and the finder may be a capability OR a surface

The strongest signal this loop produced on 2026-08-23 was not in the dataset. Instrumented work
found **seven defects in the system's own code** that its author had not found. Two were attributable
to a capability and *were* recorded — `adversarial-review` supplying citations that became the
strongest facts in two issue bodies, `deliberate-break-verifier` catching an auditor's own
methodological error. The other **five were found by the process**: an audit noticing that a
suppressed surface still offered capabilities; an agent reading `capability_propensity` and finding a
branch that recorded nothing. Those had no capability to attribute to, so they became PRs and prose
and taught the loop nothing at all.

`capability_propensity.record_find` closes that, with the finder as a first-class field:

| finder | feeds | how |
|---|---|---|
| a **capability** (with the `experiment_id` it was offered under) | that capability's **usefulness** | a verdict at `defect_found` provenance, weight 1.0, whose `corroboration` is the artifact — a defect found is an outcome, not an opinion |
| a **surface** | **binding quality** | `binding_quality(surface)` — offers, triggers, declines *and finds* for that surface. There was nowhere to put this before |

**No new store and no new event type.** A find rides on a `match` event tagged
`source=capability_find`, exactly as a decline and a binding promotion already do. Its ref is
`find:<digest>` and **not** `advice:<digest>`, so `_experiment_id()` returns None for it and
`experiments()` / `usefulness()` / `propensity()` cannot see it at all. That separation is
**structural, not conventional**: no metadata a caller could set would make a find record reach a
posterior. The only path from a find to the posterior is `record_usefulness` at `defect_found`
provenance.

**And it must not become a way to inflate a capability's standing.** `defect` and `artifact` are both
required and refused when blank — a *claimed* find with no artifact is worth nothing, the same rule
that refuses an unevidenced verdict and an unexplained decline. The binding guard, though, is the
correlated-arm discount from the section above: **ten artifact-backed finds from one judge arm total
one observation**, so the number does not move past 0.667 however many are recorded; only an
independent arm moves it. Measured on the break: removing the discount takes ten same-arm finds from
0.667 to 0.917, which is exactly the inflation this is built not to allow.

`binding_quality()` is **report-only**. `propose_bindings` and `propose_demotions` keep their
existing external evidence rules untouched — a number about a *surface* must not become selection
pressure on a *capability*, which is the ratchet the detection loop already refuses.

### Where layer 2's evidence comes from

Layer 2 needs resolved trials, and until 2026-08-22 nothing produced any: `advise()` recorded the
`match` edge, and the `invocation`/`outcome` edges had no production caller at all, so every
propensity was the prior and the cadence step said so on every run. **The tick is now that
producer** (`capability_propensity.py tick-evidence`, every tick, below the heartbeat export and
below the four steps it grades) — chosen because it is the highest-volume unattended surface, so
coverage accrues hourly with no further attention.

An observer's verdict is **not** a delivery verdict — a cadence report can never merge a PR, and
demanding one is the category error that parked eight capabilities in a measurement gap they could
not leave. For the tick-bound capabilities that `capabilities.is_observer()` confirms, *helped* means
**its report's finding set changed since its own previous run**: a defect newly reported, a
regression flagged, a switch verdict that moved, a finding resolved. Re-emitting an identical finding
set is *not* useful, and an empty set that stays empty is explicitly not useful — silence is not
usefulness. Capabilities the observer test does not confirm record that they ran and get no verdict,
because averaging an output-change question with a delivery question would violate the never-average
rule two paragraphs up.

The bounding is a correctness requirement, not a nicety: 24 ticks a day over four bound capabilities
is 96 potential data points, and a verdict written on every run would make the ranking measure the
cadence. Two independent bounds — the experiment id is scoped to the UTC day, so the ledger's
idempotency keys admit at most one verdict per capability per day whatever happens; and a verdict
additionally requires that capability's own cadence artifact to have been regenerated since the last
evaluation, which ties one verdict to one production and bounds the graded rate to ~1.3/day. The
finding projection keeps identity and verdict fields only, because `overdue`'s `silent_days` rises
daily on its own and hashing a row whole would score the monitor useful on every run it will ever
make.

**A projection grades FINDINGS, never the roster, and a changed projection is a first observation
(2026-09-22).** The activation audit's projection carried `reachable_ids` beside `by_defect`, and
`reachable_ids` is the list of HEALTHY capabilities: it moves only when a row is registered or
retired, which is the ledger changing rather than the audit finding anything. Three of its first four
"useful" verdicts were other sessions' registrations or its own false positive appearing, and every
"not useful" verdict counted the healthy rows as findings. Its graded set is now `by_defect` alone; a
capability moving blocked → reachable already leaves it. And because an edit to what a projection
declares, or a report that stops emitting a declared key, makes the next observation incomparable
with the last, `tick_evidence` re-baselines that observation and records no verdict — the same rule
as a first sighting — rather than letting the edit itself mint one.

**And a changed POPULATION is a first observation too (2026-09-22).** The firing monitor listed a row
retired on 2026-09-03 under `never_fired` on every run. Excluding `capabilities.NOT_LIVE_STATES` rows
fixed the report and would have minted a "useful" verdict for the fix, because the finding set's
CONTENT moved while its keys and its projection, the two things the rule above compares, did not. So
a report DECLARES the rule deciding which ledger rows its findings may name, under
`capabilities.FINDING_POPULATION_KEY` (the activation audit declares `live_finding_population()`
extended by its label evidence, and the firing monitor extends it by its held-off rule; both are
below), and `tick_evidence`
re-baselines whenever the declared population
differs from the one recorded with the previous observation, including "none recorded, one declared
now", which is the transition itself. The rule is read from the report being graded, so each
production is judged by the rule it was produced under, and a report that declares none never drifts.
A row retired LATER still leaves the monitor's findings and is still graded: that finding was
answered by a lifecycle action, where this one was answered by an edit to the monitor.

**A deliberately-off capability is held off, not overdue (2026-10-02).** The firing monitor listed
`issue-readiness` (its cadence step retired by default) and `range-lane-rollout` (its declared gate
blocks the delivering path) under `overdue` and `regressed` on every run. A silent live row that a
DECLARED hold keeps off is now named under `held_off`, with the hold, what lifts it, and the
findings it would otherwise be, and the report prints `overdue` and `held off` side by side. Two
declarations hold, and nothing is inferred: `gate_blocks_execution` on the declared branch of
`classify_liveness` (a `gate_reason` alone reaches the same label without saying the path that fires
is blocked), and the retirement of every cadence step that declares the row under the registry's
`capabilities` field, never a match on names. A declared-off row that is firing has no silence to
explain and is not listed. The list is reported, not graded: it moves when someone declares or lifts
a hold, which is the ledger changing (the `reachable_ids` lesson above), and its effect on the graded
lists already is graded. The monitor's declared population names the hold kinds and the three
silence findings they exclude a row from, so this edit re-baselined the grader, while a hold declared
or lifted later moves a graded finding exactly as a retirement does.

**Health 69 consumer retirement (2026-11-24).** The local tick removes the
Health 69 artifact-ingest cadence. The capability registry retires any existing
`capability:reference-sync-hygiene-test-gate` row as a lifecycle transition
while preserving its evidence. The bridge rejected ordinary producer changes
and had no acting consumer. Sync-core classifies generated sync PRs, and
Maint 68 still compiles its preview directly. The reference workflow continues
as a fixture exercise. The periodic report can still read an archived ingest report.

**A delivering row renews itself (owner decision 2026-11-28, "Auto-renew on outcomes").** Every ledger
row carries an expiry by design (GATED_TTL_DAYS, 90 days, from registration or renewal; no row has ever
been promoted to `active`), and until this date every producing capability needed a hand `renew` every
90 days: route-weights-export, published hourly since 2026-09-21 and rated `works` (outcome 93,
success 81), was days from retirement with nothing to hold it. Now the weekly switch review runs
`capabilities.auto_renew_on_outcomes` before its gate-expiry notice: every row inside the notice window,
or already retired by its expiry, whose value-chain row shows `outcome_success > 0` in the trailing
window renews through the same `renew` (reason generated, the monitor row quoted as the evidence ref);
a row with no outcomes is left alone and expires on schedule. The monitor reads expiry-retired rows on
request (`report(include_expired=True)`), so a timed-out row's own outcomes can still bring it back.
The section prints `renewed N; refused N; no outcome N (expire on schedule); delivering inside the
notice window and not renewed N` together. It renews only on the live weekly run or an explicit ledger
path, never a test's injected clock against the real ledger. Kill switch ORCH_CAPABILITY_AUTO_RENEW=0
(the notice becomes FYI-only again).

**Retired execution is a separate diagnostic.** `capabilities.invoked_after_retirement` reads the
latest retirement with no later renewal or live transition and names subsequent non-fixture
invocation events. The firing monitor and switch review's gate-expiry notice expose
`retired_but_invoked` with retirement/invocation evidence and the declared kill switch, independently
of the expiry notice window. Missing or unreadable ledgers are unmeasured, never a measured zero.
This read-only diagnostic leaves live finding populations, silence findings, `not_monitored`,
and heartbeat emission unchanged.

**A silence the row's own history contradicts is named as one (2026-10-02).** Only an `invocation`
event moves `last_invocation`, and two producers broke the reading "silent means it did not run": a
heartbeat that records a run's `success` or `failure` and no invocation, and a consult trial
(`capability_propensity.record_trigger`), which writes an invocation through `capabilities.heartbeat`
outside any tick. Four of the five rows the monitor called overdue that day had never recorded a
tick invocation: each one's "last invocation" was a 2026-09-03 trial. Three of the four ran at every
scheduled step with a success-only heartbeat. `stall-watcher` was credited per classified claim, so a
sweep that found no claims recorded nothing. Those heartbeats now record the invocation on the path
that runs, and `silence_evidence` puts the contradicting facts under each silent row: the runs
recorded later than the last invocation's tolerance window, and whether a trial set the field. It
annotates: every finding list is unchanged when the histories are emptied, and the grader projects
findings to their ids, so the edit mints no verdict. `redirect-apply-bootstrap` stays silent on
purpose. Its invocation is an authorised apply, and `switch_review` raises its ON-but-idle drain
from its invocations, so a pass that applies nothing must record nothing.

**Firing findings reach switch review with separate step evidence (2026-10-05).**
`switch_review.firing_regressions` consumes the persisted weekly `capability-firing-monitor.json`,
then reads the current ledger and the cadence registry's declared capability carriers. Each
regressed or overdue row carries the ledger's last invocation, success-stamp age and artifact mtime.
A fresh success stamp later than the heartbeat reads `heartbeat silent, step ran`; a stale stamp
reads `step last ran`. An artifact alone does not prove successful execution, and a cadence stamp
for redirect linking does not prove an authorised apply. Missing or unreadable evidence stays
UNKNOWN. The snapshot date remains visible; a newer heartbeat marks an old finding as history.
No alarm is cleared, no regression rule changes, and no owner question or automated action is added.
Route export (`route_weights_export.py`, schema `orchestrator.route-weights/v1` on branch
`exports/route-weights`) runs hourly (weekly `relearn` is unchanged), records invocation on each run and success only after an actual
publication; the published JSON preserves existing v1 routing values and adds additive
`capacity_schema` (`orchestrator.route-weights-capacity/v1`) plus a `capacity` block with per-agent
`state`, `window`, and `observed_at` from the capacity snapshot's own `generated_at`, plus
an additive `pacing` block for Codex/Claude (fractions, projection, EWMA burn, routing weight,
period bounds, reset inventory and source freshness; no credentials). `pacing.py` defines the
weekly window and constants once. States retain their schedule/projection rules; routing weight
uses a time-aware budget: `C = (1 − r_eff) + n_usable`, counting unconsumed banked resets
expiring after now (each Codex reset restarts its period; Claude uses its banked count).
In fractions/hour, `s = max(0, C − u) / max((T1 − t)/1h, 1)` and
`ḃ_period = u / max((t − T0)/1h, 1)`. With the single `BURN_WINDOW_HOURS = 6`,
`w = min(1, span_h / BURN_WINDOW_HOURS)` and
`ḃ_eff = w·ḃ_short + (1−w)·ḃ_period`; undefined short burn uses the period average.
The target is `clamp(s / ḃ_eff, 0, 1)`, or 1 when effective burn is nonpositive.
For `u < 0.5`, the target is at least 0.5 unless `span_h >= 6` and the measured
projection `ũ > 1`. This floor applies to the target on every tick, so repeated
short-history ticks cannot compound the movement cap into starvation. A prior
below 0.5 still recovers by at most 0.25 per tick.
Ticks compute this even at zero weight and limit changes to 0.25; actual exhaustion/latched
quota failures force zero immediately. A source-only change keeps the prior weight within
the same pool and period. Reports print budget, usable resets, all hourly rates, target,
previous/current weight, and the oldest-expiring reset the pace would consume. The capacity tick
appends source-labelled observations and snapshots even while shed. Codex weekly percent/reset epochs come from timestamped rollout token-count events;
Claude uses desktop weekly history. Unknown/stale pacing preserves native routability; shared
ccusage totals never become per-agent percentages. Both burn-rate aliases are retained.
`router.select_agent` preserves load/late/state/policy/drain tiers and samples tied pools by
posterior × pacing weight (× the comparative tilt when the LP's assignment is live) within Codex/Claude only (legacy exploration runs first), then falls
back to zero-weight warn pools, then pacing-shed pools with
`fail-toward-motion`; auth/model/manual holds retain authority. The plan and persisted dispatch
metadata carry all candidate weights and projections. `capacity.py pick-agent` exposes that same
selection for the separate relay follow-up; it prints the agent on stdout and evidence on stderr.
The relay's existing `rate_incidents.py record-lane-round` exit hook imports
`$HANDOFF_PACING_LOG` (default `$HANDOFF_DIR/relay-pacing.log`) through
`feedback.ingest_relay_pacing`. **`windowed-capacity-policy` owns this consumption**, though its
value-chain row has not counted it since the relay retired (opener-core's choices, above); there is
no second relay-pacing capability or grading row. Version `relay-pacing-v1` stores source,
chosen, candidates, states, weights and fallback in sanitized Brain decision events. Prefer an
explicit `decision_id=<id>` on each pacing line (via
`rate_incidents.py append-relay-pacing-decision` or `generate-relay-decision-id`) paired with
`record-lane-round --relay-decision-id <id>` so interleaved opener/closer rounds join by id.
Legacy lines without an id still join only when exactly one same-lane decision sits between
consecutive exits and matches the observed receiver. Multiple decisions, same-second exits,
receiver changes after preflight, unfinished rounds, unknown/mismatched ids and missing
evidence remain uncredited; they must not be called acted on merely because selection was
logged. The source event and accepted influence edge retain the decision time, so rereading or
delayed import does not move evidence into another monitor window. One-to-one binding prevents
late exits from reassigning a decision. The existing hook accepts Codex, Claude, Cursor and
Muse. A joined round records completed / failed / rate-limited and the chosen agent; the
existing value-chain row counts the observed terminal round as `outcome`. Operational
`outcome_success` counts joined rounds with `status=completed` and `exit_status=0`,
and durable-delivery successes on non-relay edges remain in the same total
(`success_scope`); a lane exit never creates a PR verdict, merge, or durable-delivery
claim.
The value-chain row no longer reads these relay events (2026-12-22): the relay is retired, and the
row counts opener-core's own choices instead.
Mirror sync activates the importer and record hook; the host-owned `handoff-relay.sh` must
emit and pass the decision id after merge for the explicit-join campaign pass. See
`docs/LANE_ROUND_FEEDBACK.md`.
`capacity.py pacing-report` queries completed-period usage, incidents with another pool ok, and
non-Codex dispatch share in constrained versus ok hours; missing populations stay unmeasured.
`switch_review` prints that weekly check. Reset inventory and calibration are local runtime data;
see `docs/capacity-pacing.md`. Semantic change detection includes damped capacity state, period-end moves over one hour and
usable-reset counts; usage, clocks, burn/schedule/projection drift and diagnostic weights are silent. A capacity
state change (worsening or recovery) is held until two consecutive tick snapshots show that state.
`route_weights_export.py --record-capacity-tick` reads local `capacity.json` on every tick, before
publication due/backoff checks, and persists state/count/observation time in
`$ORCH_STATE_DIR/route-weights-capacity-ticks.json` beside the cadence stamps. A different state,
a missing/stale snapshot or an observation gap over two hours resets the count; re-reading the same
snapshot does not increment it. The second distinct tick is the drain. While held, the complete
published pool row is retained (including its pacing state), and the tick prints both quantities:
`[cadence] capacity publish held: <pool> local=<state> published=<state> seen=<n>/2`.
An initial publication or malformed-capacity repair establishes the baseline. Publication still requires
`ORCH_ROUTE_WEIGHTS_PUBLISH=1`, preserves evidence gates and failure backoff, and immediately pushes
damped state, `period_end` moves over `PERIOD_END_TOLERANCE_S=3600` seconds, or
`resets_available` changes against the
fetched remote artifact, along with existing non-capacity triggers (including learned weights).
Usage, routing-weight, burn-rate, measurement and other capacity diagnostics do not trigger pushes;
they remain in the published block and ride along with a trigger or a refresh once the published
`generated_at` is over 24 hours old (`PUBLISH_REFRESH_FLOOR_S`), or its age is unmeasured.
The refresh floor is 24 h for non-state diagnostic diffs; comparative/lambda drift and all
`comparative_*` ranking/reserve row fields do not trigger pushes. They still ship with the next
trigger or refresh. Worst-case published `used_fraction`/`observed_at` staleness is about 25 h
(24 h plus one tick) without another trigger. The 2 h hold bound measures propagation of a
persistent state change, not absolute diagnostic age: a held row retains its previously
published numbers, which may already be old. Repeated state flaps can extend that age.
An accepted state push carries fresh numbers. Workflows uses only capacity state; a consumer
gating on `observed_at` freshness would be misled by this diagnostic age. Posteriors and
`exploration.policy_version`
are untouched by damping. `python3 src/route_weights_export.py --publish-lag` reads the local snapshot
and fetches the same remote branch into disposable storage, without persistent writes, heartbeats
or publication. It prints local snapshot age and each pool's local/published state, published
artifact `generated_at` age (`published_age`), optional pool observation age (`observed_age`)
and `lag=ok|STALE|held(n/2)` (stale mismatches exceed `PUBLISH_LAG_STALE_S=7200` seconds);
an unchanged old artifact can still be in sync. Fetch failure
prints `published=unmeasured`; only a fully measured match prints `all pools in sync`.
With hourly successful ticks, a persistent state change reaches publication within two ticks
(default at most two hours). Switch-off, failed/backed-off publication and skipped ticks can extend
that bound and remain visible as lag. Recheck the live local/published comparison on 2026-10-19;
merge and offline tests alone do not prove a day of successful production ticks.
Rail exercise records invocation without
`--record`, which governs exercise verdicts only.
The learner and exporter share feedback.py's instance DB selection: explicit DB, DB environment,
runtime environment, state environment, then shared default (with private `DB_PATH` patches
supported). CLI `--state-dir` selects output/diagnostics only. Export reads never create or migrate
a DB, and log its absolute path and source version before later work. The publish guard rejects
version zero/invalid and all-false task evidence absolutely. Partial per-task evidence loss requires
explicit `--allow-evidence-regression` regardless of age, preserving source660's original contract.
`route-weights-regression-hold.json` records diagnostics only; recovery or explicit partial override
clears it, and changed regressing task sets restart its timestamp. Capacity-only changes with
identical task evidence publish immediately. Refusals print task count and infinite hours to drain,
plus the required flag for partial loss. Overrides log the reason. Commit provenance records the
resolved DB, source version and Git identity (or `orchestrator-export`). Shadow output remains
available for diagnosis.
Routing economics extends this existing export rail in shadow (`comparative.py`, #676).
Absolute advantage orders agents by durable-PASS posterior; comparative advantage orders
`q[a,k]*V[k] - (lambda[a] + p[a])*c[a,k]`, with V defaulting to one. Lambda is the
capacity dual of the exact continuous LP maximizing `sum x*(q*V-p*c)` subject to
`sum_k c*x <= B` and `sum_a x <= D`. A pure-Python dense two-phase simplex uses Bland's
entering/leaving rule; the nonnegative <= inputs provide an immediately feasible Phase I
slack basis. Phase II slack reduced costs give capacity lambda and demand mu. Slack pools
have exactly zero lambda. Assignment records fractional runs per class/agent, and unmet
demand is explicit. Tied comparative scores prefer the optimal allocation, then agent name.
No downstream consumer or learner order changes: the additive `comparative` block has schema
`orchestrator.route-weights-comparative/v1`, the enclosing export remains `/v1`, and every
ranking entry gains an integer `comparative_rank` or null with a reason. Reserve separation
and exploration policy identity stay intact. This adds no dispatch path or lifecycle.

The adapter prefers `agents[agent]["pacing"]` (#680), falling back to `pools[pool]["pacing"]`.
It accepts numeric `burn_rate_per_day` or `burn_per_day`, honors the shared pacing `stale`
flag, and reports the actual missing agent/key. Legacy inputs without `stale` use
`pacing.STALE_AFTER_SECONDS`; missing/future observation timestamps remain unmeasured.
Unknown `resets_available` does not block measurement: the LP consumes `effective_reserve`.
Budget is remaining-period capacity `B[a] = max(0, (1 - effective_reserve) - used_fraction)`;
negative balances are clamped to zero and labelled `over_reserve`. A missing reserve yields
an unmeasured B with reason `effective_reserve missing`; no reserve is guessed.
`allowed_fraction` is allowance-to-date, retained only as FYI, never used as the budget.
Cost is burn/day divided by observed runs/day, times the local class/agent
mean-token ratio (otherwise 1.0, explicitly imputed). Demand is trailing-window class run
count times seconds remaining divided by window seconds. The common horizon is the earliest
period_end of fully measured agents. Only latest-version quality cells with n_obs >= 20 count,
including classes outside the hosted export. Measured agents alone enter the LP; excluded
agents retain null lambda/rank and reasons, with status `partial` when some are measured.
An agent whose capacity model has no pacing contract by design (every model except `ccusage`,
where 429-shed is the authoritative limiter for the other models) is ordinarily listed in
`excluded` with reason `excluded: no pacing source` and does not make the result `partial`
(owner 2026-11-11: cursor and vibe held it at `partial`, so routing could never go live).
Cursor lane dispatches capture the CLI's terminal JSON and print its decoded message in the
run log. Ledger reconciliation records Composer 2.5 list-price dollars from the result's
model and token counts, or a per-run reason when usage or pricing is unavailable. Later ledger
completion or done-marker evidence can recover latency while preserving that cost. With at least
20 `cursor-cli-json` prices in the window, Cursor enters the LP at its mean dollars per run,
subject to task demand. It has no modeled pool cap or capacity dual. If all Cursor runs in the
window reported absent usage, the exclusion names that reason. A cost-only solve uses the
observation-window duration to project demand when there is no measured pacing horizon.
Other statuses are `optimal`, `infeasible_inputs`, and `inputs_unmeasured`. Subscription price
is zero; Muse or explicitly metered pools require complete list-price observations. Reads
never create or migrate the Brain.

`route_weights_export.py --comparative-report --window-days 14` reads
`$ORCH_STATE_DIR/capacity-ledger.ndjson`, filtering event=pacing_snapshot and using ts.
Legacy pacing-history.ndjson is also read when present. It retains the latest snapshot per
UTC hour and compares Codex/Claude over each snapshot's trailing run window without future
runs. A missing third agent cannot block this pass number. The window verdict requires
`hours_measured/hours_observed >= MIN_MEASURED_HOUR_SHARE` (0.5); failed hours count only
against that share and their reasons print separately. Measured slack prints
`not_testable_slack`; otherwise the report prints classes_differing N. This is observed-hour
coverage, not a claim that absent hours were measured. The CLI returns before heartbeat,
export writes or publication. The published comparative block and every `comparative_*`
ranking/reserve field are shadow diagnostics: none triggers republication. They ride along
with a meaningful routing/capacity change or the 24 h refresh floor. Switch review computes
the same report from local snapshot/Brain inputs and prints one summary line.

`comparative.route_enabled` (#1316, read by the hosted router in Workflows
`agent_delegation_policy.js` and locally by `router.select_agent` behind `ORCH_LOCAL_COMPARATIVE=1`
(#1433), sorting by `comparative_rank`, unranked last, within a capacity tier and recording
`route_source="route_weights_comparative"` when it changes the pick) is true when
now >= `ROUTE_GO_LIVE`, the result is `optimal`, and incidents since go-live do not exceed the
baseline rate (the 14 days BEFORE go-live) times elapsed days, floored at one day. That last test
is a rollback after go-live, never a precondition: before go-live both windows predate any routing
change, so comparing them measured fleet quota trouble that routing could not clear. A `partial`
export reuses the last `optimal` result saved in `$ORCH_STATE_DIR/comparative-last-optimal.json`
for up to 24 h (`held_from`, `held_age_seconds`, `held_because`); past that, or for any other
status, the flag is false with the reason. Only the live export reads or writes that file.
**The LP's assignment tilts the measured-pacing draw (owner, 2026-11-27, campaign P3).** The rank
above is a tiebreak inside `scored`, and the measured-pacing draw (`_pacing_choice`, taken whenever
Codex or Claude pacing is measured, which is nearly always) never reads it: before this change the
comparative rank decided 0 of 48 opener starts after go-live, while the LP sent implement work to
Gemini and Codex, the scarcest pool, took 45% of it. Now, when `route_enabled` is true and the export
carries `comparative.assignment[task_type]`, each candidate's draw weight is multiplied by
`floor + share`, where share is the agent's fraction of the LP's assigned runs for that class and the
floor is `COMPARATIVE_TILT_FLOOR` (0.25, `ORCH_COMPARATIVE_TILT_FLOOR`, never zero). The floor is the
owner's choice over following the LP directly: the LP is linear and gives all-or-nothing splits, and
families it cannot measure yet stay in the draw. Those are Muse and agy (fewer than 20 judged runs on
any class). Vibe was one until 2026-11-27: its plan looked flat, but its refusals read "Vibe budget
exhausted" (HTTP 402), a dollar budget spent at Mistral API rates, and the CLI writes that same unit
per session (`stats.session_cost`, prompt and completion tokens) under the lane runtime home.
`adapters.vibe_session_cost` joins a run to its session(s) by the run header's `cwd=` and the run's
start/complete window, `ledger_reconcile` records it as `vibe-session` (refused, zero-token sessions
are not prices), and `comparative` treats Vibe cost-only like Cursor once 20 runs are priced. 764 of
1,264 lane Vibe runs priced from their sessions (mean $4.59, median $3.22 per run). Cursor was one until 2026-11-27: its CLI
result carries `usage` (input, output, cache read and cache write tokens) but no `model`, so
`adapters.cursor_result_cost` priced none of it. It now prices from the run's requested model
(`cursor:composer-2.5` on the ledger start row) at Composer 2.5 list prices, cache tokens included,
and `ledger_reconcile` re-prices runs it had recorded as unpriced (56 lane runs since 11-13). The
daily `ledger-reconcile` step had also failed 118 ticks in a row since 10-24 with its output sent to
/dev/null, so nothing priced Cursor even when a parser could have; the tick now logs that step to
`ledger-reconcile.log` and puts the last line in the failure hint. The tilt is recorded in
`pacing_decision.comparative_tilt`: floor, shares, and `tier`, each drawn candidate's weight without
(`base`) and with (`tilted`) the tilt. `route_source` keeps its meaning.
Fail-toward-motion is untouched, and `ORCH_LOCAL_COMPARATIVE=0` turns the tilt off with the rank.
**Muse's work ladder (owner, 2026-11-27, campaign P3 gap C).** Muse was a late implement seat, drawn
only when no other seat had capacity, so it gathered 17 implement runs in two weeks and the LP could not
rank it. `muse_ladder` gives it simple work first and harder work as it succeeds. The rung belongs to
the work: 1 is `mechanical` (Muse now sits in that table as a late seat) and `implement` issues with
1-2 tasks; 2 is 3-4 tasks; 3 is larger. An issue of unknown size has no rung and never lifts Muse. The
opener passes the issue's `## Tasks` count as `choose_mode(size_tasks=...)`. On work at or below
Muse's level, `select_agent` stops treating Muse as late, so it joins the ordinary draw at the tilt's
floor (about 12-15% of those draws). Muse's level is computed from the Brain on every read: level 1
is always open; level L+1 opens at 5 or more resolved rung-L outcomes, 80% or more of them durable;
a rung that falls below the bar closes the rungs above it again. The rung is recorded on the run
(`route_decision.muse_ladder`), so outcomes are counted against the work Muse was given. Measured
rung-1 demand in the 14 days to 11-27: 61 mechanical runs and 20 issues of 1-2 tasks. Kill switch
`ORCH_MUSE_LADDER=0`; `python3 src/muse_ladder.py` prints the level and each rung's count and rate.
Pass number (criterion): Muse has 5 or more resolved rung-1 outcomes, and the printed level equals
the rule applied to them.

**The decision reaches the run record (2026-11-27).** The opener's local start and the local loop's
rotation and closer-core's repair start all name `delegate --agent` themselves, so their runs were
stored as `caller_pinned` and the router's decision was dropped: 0 of 21 local implement runs after the
tilt's deploy carried it. Only 9 of those 21 were router decisions (4 opener starts, 2 local-loop
rotations, 3 closer-core repairs); the other 12 were local-loop rounds that continue the PR's agent (6)
and experiment arms (6). `router.route_decision_record(pick)` keeps the chosen agent, `route_source`,
the pacing policy and the tilt; `choose_mode` returns it as `route_decision`; the local loop's
rotated-to round passes it as `delegate --route-decision`; `dispatcher._routing_metadata` stores it on
the run. The opener (`~/.codex/opener-core`) and closer-core's repair (`~/.codex/closer-core`) live
outside this repository; they pass the flag only when the deployed mirror's `dispatcher.py` advertises
`--route-decision`, so their runs carry decisions from this change's mirror deploy onward, never before. The run stays `caller_pinned`, so exploration_review never credits the router for it.
Pass number (two criteria, no dates), read only from runs whose `routing_metadata.route_decision`
carries a tilt: over the first 50, the share that went to an LP-assigned family exceeds the share the
same draws would have given those families without the tilt (from `tier.base`) by at least half the
shift the tilt intended (from `tier.tilted`); and once 30 of them have a resolved durability,
durable / (durable + broke_later) is at least 95%. Each decision is graded against its own baseline, so
the LP's assignment changing between exports cannot move the bar. The first version of this pass number
(at least 40% of all local implement starts to the families assigned at read time, baseline 13.6%)
was wrong twice over: the export's assignment grew from Gemini alone to Claude, Codex and Gemini, whose
pre-tilt share was already 65.7%, and it counted runs no router chose.
**Value-chain monitor row (`comparative-tilt`, 2026-11-27).** Declared `wired` in `KNOWN_GATES` beside
`route-weights-export` (`entrypoint` `router.py:_pacing_choice`, `flags_defaults` `ORCH_LOCAL_COMPARATIVE=1`,
kill switch `ORCH_LOCAL_COMPARATIVE=0`, bound on `rail-exercise:routing`). `value_chain_monitor.py` reads the
Brain's `runs` and `outcomes` tables directly: demand is local implement runs with `routing_metadata.route_decision`;
invocation is those carrying `route_decision.comparative_tilt`; usable requires positive `base` and `tilted` tier
weight sums; acted_on requires a non-empty `agent`; outcome counts `durability` in (`durable`, `broke_later`), and
success counts `durable`. An unreadable Brain leaves all counts `None` with a reason, never `0`.
The live pass number requires at least one differing class with measured Codex and Claude prices
over the 14-day pacing-history window, checked no earlier than 2026-11-07 and 14 days after
the first #668 state. Fixture success does not meet that live pass number or enable consumption.
Dedup: firing history and its ledger-only silence annotation already existed; the weekly reader
and independent cadence evidence were missing. Existing heartbeat repairs from main are retained.

**And a consult trial is not a switch doing anything (2026-10-02).** The switch review's idle rule
read `last_invocation`, which a trial moves from any session, so one rail-exercise round on a
switch-mapped capability made an idle ON switch read active for `REVIEW_DAYS` and hid the drain its
row carries. It now counts non-trial invocation EVENTS through `capabilities.split_invocations`, the
one split `silence_evidence` reads too, and a `last_invocation` no event recorded counts for
nothing: a causal reconciliation sets it from the influence edges the outcome bridge draws from lane
consult trials' verdicts, which is a trial through a second door. Each idle row names what it left
out beside `idle_days` (`trials_excluded`, `newest_trial_days`, `no_event_days`), and the review
declares the evidence it counts in its finding population, so the edit re-baselines the grader
rather than minting a verdict. Latent when fixed: four of the six switch-mapped capabilities had
only trial invocations, all older than the window.

**The activation audit's own history applies the same rule (2026-09-23).** `progress()` diffs
`reachable_ids` against the last snapshot, and a not-live row is kept out of that set, so a capability
that was reachable and was then retired read as REGRESSED in the scorecard. It is now named under
`retired_since`, by status, from the report's `not_audited`, and `regressed` keeps only the rest. That
reading holds only against a snapshot drawn from the same population, so each snapshot records the
population the report declares, and a snapshot that predates the record, or was drawn from another
population, is an UNKNOWN BASELINE: nothing is compared against it rather than guessing which of its
rows were live. An undeclared population matches nothing, not even another undeclared one. That is
the opposite of `tick_evidence`, where most graded reports declare no population and must stay
comparable; the audit always declares, so an absence here can only be a missing record. A report that
declares none says so and names the fix, because no snapshot of it could clear the state. Otherwise
the drain is the tick's daily `--snapshot`, which records unconditionally, so the state lasts one run.
It is deliberately not re-baselined on every retirement: that would blank the comparison on the day of
a lifecycle action and hide any real regression in the same window.

**The audit's advisor-reach sub-report applies the same rule (2026-09-24).** `advisor_reach` probes
live rows only but computed `regressed` as the baseline minus what it reached, so a RETIRED baseline
capability would have read as a reach regression in the artifact's `advisor_reach` block. Every
baseline id now lands in exactly one of `reachable`, `regressed` and `baseline_not_live` (by status),
on the unreadable-advisor return too; an id with no ledger row stays `regressed`, because silence must
never read as a pass. The direct-entry half still measures the dispatcher-derived MAP:
`direct_entry_targets` and `direct_entry_regressed` never read the machine-local ledger, because that
baseline exists to catch a dispatcher edit that narrows reach, and a retirement must neither mask the
edit nor read as one. A not-live map target is named beside the map as `direct_entry_not_live`, and
the two fields that claim reach, `direct_entry_only` and `total_reachable_count`, count only targets
with registered, live ledger rows. An unregistered target remains in the code-derived map but is not
offerable, so it is not reach. Four of the five declared-baseline ids are map targets as well, so a
retired one left `reachable` and came straight back through the map. None of it reaches the graded
projection:
`advisor_reach_regression` attaches only to live rows, whose membership in `regressed` is unchanged,
so `by_defect` is identical for every input and no verdict is minted. Latent when fixed: the ledger's
one not-live row was in neither baseline.

**A repo the audit could not read is unknown, and the audit declares it (2026-10-04).** Its fleet
label index was a 7-day cache, refreshed with one `gh label list` per fleet repo; a failed read was
skipped and the refresh was then written as fresh regardless. So a refresh during an outage cached
an EMPTY index for a week, a partial failure dropped the failed repos for a week, and a stale but
good index was wiped by the refresh meant to renew it. Against a fake `gh`, every read failing
removed `vocabulary_mismatch` for the week, and the four repos carrying `testing` failing asserted
`label_absent_from_fleet` for a label four of twelve repos carry. Both move `by_defect`, so the
outage itself would have been graded, in both directions. Each repo now keeps its last good labels
and when they were read. A failed read keeps them, is reported under `unread` with its reason, and
is retried by the next audit run, an hour later at the soonest. A repo with no labels at all is `unknown`: `label_coverage` reports it
beside its counts, and `label_absent_from_fleet` is asserted or ruled out only when the answer would
hold whatever that repo carries. The report declares the label rule and the repos never read in its
finding population, so an observation drawn while any repo was never read re-baselines
`tick_evidence` rather than being graded, and the declaration being new made the first report after
the change a first observation too. Last good labels are not declared: a finding drawn from them is
the one the last good read produced, and it is graded as usual. Latent when fixed: the live index
held all twelve repos and `by_defect` was empty.

### A DECLARED BINDING WITH NO CALLER IS THE SAME DEFECT AS NO BINDING

Layer 1 is offered to a surface *by that surface's own consult*. So a surface nothing consults is a
table entry that can never be selected, can never earn evidence, and can never be ranked — the gate
starving its own drain, one level down from the concealment rule above. Measured 2026-08-23: **22 of
43 capabilities were bound to NO surface at all**, and two whole surfaces (`ci`, and every phase of
the tick) had bindings with no caller.

Two callers close that, and the second is the same mechanism as the first — `advise()` plus the
`match` heartbeat, never a second one. (A third row named a `ci` caller, `verify.py`'s
`ci_consult_line()`; it was never committed, and `ci` is declared `NO_BINDING` because nothing
consults it. Corrected 2026-09-23.)

| Surface | Caller | What bounds it |
|---|---|---|
| `tick` (4 capabilities) | `capability_propensity.tick_evidence` (PR #37) | one verdict per capability per UTC day, gated on artifact regeneration → ~1.3/day |
| `tick:<phase>` (14 capabilities) | `capability_advisor.py --consult-tick-phases`, at `ORCH-ANCHOR: tick-phase-consult` | consult text stable per (surface, UTC day); the match heartbeat is idempotent on its digest → 34 events on the first tick of a day, 0 on the other 23. **No verdicts at all**, so #37's ceiling is untouched |

**The tick is sub-surfaced for exactly the reason `repo-audit` is.** 18 of the 43 capabilities live
on the tick; binding all 18 to `tick` would rebuild the too-many-tools condition inside the tick.
The five phases — `tick:capacity`, `tick:dispatch`, `tick:experiments`, `tick:redirect`,
`tick:learning` — are the tick's OWN names, taken from `orchestrate.sh`'s first line ("capacity ->
discover -> plan -> dispatch"), its `--- Learning cadence ---` heading and its `[cadence] redirect
…` / `[cadence] experiment follow-up` blocks; most of the capabilities bound below carry a
`{"kind": "tick_phase", "name": …}` matcher naming the very phase they land in. Each phase resolves
to 6–8 rather than 18.

**The bare `tick` set does not move, and that is a constraint rather than a preference.**
`capability_propensity.TICK_SURFACE` is `"tick"`, `tick_evidence()` grades exactly
`binding_for("tick")`, and its selftest requires every capability with a `TICK_FINDING_FIELDS`
projection to be in that set. Moving those four into a phase would silently zero the only producer
of layer-2 evidence in the system — so the phases ADD, and the phase contexts inherit the four
surface-wide observers for the same reason `repo-audit` declares `offload` surface-wide.

**And a capability no surface may offer says so.** `local-model-profile-trial` is the one ledger row
that is deliberately unbound — the quarantine-only trial transport — and it is declared with
`NO_BINDING` and its reason rather than left absent, because silent absence and deliberate emptiness
must not look alike.

**Demotion is the drain.** Bindings that could only grow end with every surface holding all 43 —
the exact condition binding prevents. Two rules propose removal, and they read **disjoint
populations**: `never_triggered` counts offers where nothing was said (`not_triggered_silently`)
across `DEMOTION_MIN_TRIALS`; `declined_with_reason` counts *demotable* declines across
`DEMOTION_MIN_DECLINES`, a much lower floor because a stated reason is much better evidence. A single
trigger at that surface disqualifies both — something actually used there is not a demotion candidate
however often it is passed over. The disjointness is not tidiness: counting declines as silent offers
lets an honest decline of a *correct* match trip the rule meant for capabilities nobody spoke about.

**A DECLINE IS A THIRD STATE, NOT A NEGATIVE OUTCOME** (`capability_propensity.record_decline`, CLI
`decline`, MCP `capability_decline`). Two independent audit rounds on 2026-08-23 reached the same
finding: propensity carried information exactly once, because most candidates sat at the
uninformative prior, and the missing input was not more consults but reasoned rejections — a
capability declined on repo-specific grounds looked identical in the ledger to one nobody ever
considered. So `triggered` / `declined` / `not_triggered_silently` now partition the candidate set,
and *never considered* is the fourth case of not being a candidate at all.

The discipline that makes this safe is a separation, not a convention. A decline means the capability
did NOT run, so recording it as an `outcome` would bucket it into `not_useful` — asserting we tried
it and it did not help, about something that never executed, corrupting the one signal declines
exist to sharpen. A decline is therefore carried on a `match` event (it genuinely *was* offered)
tagged `source=capability_decline`, and `usefulness()` reads `outcome` events only. There is no code
path from a decline to the posterior. `propensity()` reports the decline count **beside** the
posterior for exactly this reason: "prior, no evidence" and "prior, no evidence, four reasoned
rejections" are opposite readings that were previously identical. A decline requires a reason and is
refused without one, the same way `record_usefulness` refuses an unevidenced verdict.

`detect` enumerates every surface that has either a declaration or evidence, not only the declared
keys: `repo-audit:dimension-1` has no table entry of its own — it inherits `offload` surface-wide —
so three independent audits declining `offload` there were recorded and never read. A drain that
cannot see a surface cannot drain it, and the surfaces most likely to be over-bound are exactly the
ones that only inherit.

Attribution is on the event: the advisor records the `surface` on each `match`, because it recorded
only `skill` before and the CLI has no `--skill` flag — so every `--surface` consult wrote
`skill: null` and its whole control arm was unattributable to the surface that produced it.

**And a decline has a KIND, because the kinds imply opposite corrections.** One undifferentiated
"declined" column licenses the wrong fix. A third audit round on 2026-08-23 separated them and the
separation is the finding: `testgen-lane` matched **correctly** three times in a read-only audit and
was structurally impossible every time (no commit target), while `offload` was declined at 9 of 12
surfaces because it is declared surface-wide and a one-subsystem audit has nothing big enough to hand
off. The first calls for no change at all; the second calls for a precondition or a narrower
declaration. And `frontend-verifier` — declined on two frontend-less repos, then the
second-strongest finding of an audit on a repo that *does* have a display surface — is the same
lesson from the other side: two negatives are not a verdict on a binding.

So `demotable` is a property of the **kind**, declared once in `DECLINE_KINDS` and read by exactly
one lookup — as is `repairable`, its independent twin (see the repair channel below).
`wrong_match` and `scope_too_small` may demote; `precondition_unmet`, `no_landing_zone`,
`gated_off`, `deferred` and the `unspecified` default may not — they are counted and reported, and
cannot clear the floor. `precondition_unmet` is the load-bearing one: the correct response to a
capability whose condition does not hold here is to **evaluate the condition, not to weaken the
binding**, which is why it is recorded and inert. An unknown kind is refused rather than coerced,
because a typo silently becoming `unspecified` would discard the classification the caller believed
it had made.

First live run found a real gap: `deliberate-break-verifier` showed 69 hand-done instances in 1,765
closer rounds while bound only to the opener, and the loop promoted it. **It must not ratchet:** raising selection pressure whenever a capability was not chosen,
while "should have been chosen" is partly derived from that capability's own advocacy, optimises the
measured number rather than usefulness. Promotion is therefore gated on an *external* signal (1 or 3
above), never on the advisor's own naming.

### A capability can be one output FORMAT away from being the right tool

The same audit reached for `deliberate-break-verifier` at `repo-audit:phase-4`, called it *"a
genuinely close match to what I did by hand"*, and ran the break-then-revert itself anyway. The
reason was not a capability mismatch: `AGENT_ISSUE_FORMAT` requires a named test gate with the raw
before/after console output **quoted verbatim** into the issue body, and `local_verify.verify()`
returns a structured verdict whose console output is JSON-escaped inside it. Every audit on record
has re-run the same proof by hand for that reason — a **packaging** mismatch, and the cheapest kind
of finding to act on.

`local_verify.break_transcript()` renders the two halves the result already holds (`red`, `green`)
as the quotable block, and `--transcript` prints it. It captures nothing new and changes no verdict,
no exit code and no consumer: the exit code is computed above the rendering choice, because a
rendering flag that could move a gate would make the artifact and the gate two different answers to
the same question.

**A quotable artifact must not overstate, because its caveats do not travel with it.** So every
caveat is stated *inside* the block: the hollow nodes PR #114 named, an `INDETERMINATE` per-node
pass, and one new guard. `--test-path` takes files and directories, so a pytest **node id** is
silently not copied into the base tree; the base then runs without that test, the command fails with
*"file or directory not found"*, and the rolled-up verdict is `PASS` — red because the test was
**absent**, not because it **failed**. `uncopied_test_paths()` detects exactly that and the
transcript leads with `THIS IS NOT A VALID DEMONSTRATION`. Reported, never gated: the verdict is
deliberately unchanged, and a selftest pins that it is.

**And a second cause of the same banner, from the opposite direction (2026-08-25): the overlay can
carry the FIX.** The overlay is meant to add the candidate tests and nothing else — but when the fix
itself lives *in test files*, the default `--test-path` scope ("every changed test file") is every
changed file, so the base tree after the overlay is identical to the worktree in every file that
differs. RED and GREEN then run the same code. Measured on Counter_Risk #964, where scoping
`--test-path` to only the new module was load-bearing and had to be known in advance; the run
otherwise reports `FAIL_HOLLOW` with every candidate node named as a tautology — a confident
statement about the TESTS, and a false one, whose fix is the opposite of the one it implies.
`overlay_covers_every_change()` is the exact condition rather than a heuristic about which files look
like tests, and it is conservative: it fires only when *nothing* is left uncovered, so the correct
usage can never trip it. Both causes now come from ONE predicate,
`local_verify.invalid_demonstration()`, consumed by the transcript **and** by the result dict — the
JSON consumer is the one being misled, and until this the finding reached only the rendered text,
which is the delivery defect `how_to_use` already paid for once.

## Gate 2 — the usability review panel (`ux_review.py`, built 2026-06-22)

Frontend work has two gates. **Gate 1** is `frontend_verify` (a deterministic rail: assert→click→assert
on the accessibility tree — *does the control do what it claims*). **Gate 2** is `ux_review` — an
evidence-bound *usability* review by an anonymized panel of ≥4 evaluator backends plus an adversarial
critic, scoring five dimensions (`wired` / `usability` / `help_clarity` / `workflow_productivity` /
`truthfulness`) where every sub-8 score must cite screen + click-path + expected-vs-actual (no abstract
findings). `truthfulness` (2026-09-20) asks whether the figures and verdicts on a surface are DERIVED
FROM THE USER'S INPUTS, judged only from the bundle's `substance` block (per computed surface: two
materially different inputs, their outputs, the diff). It exists because the other four score
rendering and completion, and trip-planner rendered the same `$1,160` for every destination and party
size across ten reviews without any of them able to object. Two pieces of it are rails, not judgment:
`ux_review.substance_findings` turns every probe whose output did not move into a severity-4
`fabricated_output` finding regardless of panel scores, and `ux_review.substance_gaps` lists every
computed surface the bundle declares but did not probe, which `gate_decision` prints by name as
`substance_unprobed:N` and refuses to call done. (No new stage or role; the loop diagram is unchanged.)

Per the rule above — *an LLM review panel is a **supplement** to a gate, never a replacement* — the
**panel is LLM judgment, not a rail.** The **rail is the deterministic `ux_review.gate_decision`**, which
marks a frontend "done" only when Gate 1 passed AND the panel's `overall_median ≥ threshold` AND there is
no severity-4 blocker. The panel reuses `exp_abcd`'s anonymized-evaluator machinery (`_eval_command`,
`_ensure_min_evaluators`, `_extract_json`) and launches with `dispatcher._net_hygiene_prelude()`
(proxy-scrubbed to match the fleet's clean env).

It is a **new feedback *source*, not a new surface**: it writes the existing `feedback.evaluations`
(per-evaluator UX scores), `evidence_gaps` (the self-evolving "what evidence did I lack?" growth layer),
and `human_calibration` (the weekly owner spot-check that anchors the panel). `ux_review.cross_repo_patterns()`
queries `evaluations` to surface a flaw recurring across apps as a prior for the next review. Evaluator
disagreement (score spread ≥3, or a contested severity-3/4 finding) is **flagged → routed to human
calibration**, never averaged away — so "the panel agreed" can't masquerade as "the panel was right."

**The score is not the deliverable — the improvements are.** `ux_review.synthesize_improvements(report)`
mines the panel for *how to make it better*: it preserves every distinct per-evaluator `fix_hint`
behind each corroborated finding (the merge used to keep only one) and ranks them by
severity×corroboration, and it surfaces the unioned `evidence_gaps` as the **coverage to drive next
pass**. Two operational disciplines (in the `/ux-review` skill, not the orchestrator rails) keep this
honest: (1) a **full-coverage pass** — drive *every* primary surface, recording a `coverage` ledger in
the bundle so a happy-path-only review can't post a falsely clean score; (2) a **diff-anchored in-repo
`docs/ux-review/REVIEW_LOG.md`** — each run records the reviewed commit SHA + coverage + finding
dispositions, so the next run `git diff`s that SHA→HEAD and concentrates on new + likely-affected
functionality. These extend the existing component; they add no new rail, role, or `feedback.py` surface.

## RedirectAgent — the first role (built 2026-06-19, retired 2026-11-28)

> **Retired 2026-11-28 (owner decision).** In the 90 days to 11-28 the role was called on 1 of 26
> real stalls (589 of its 591 runs judged lanes that were not stalled), gave 0 usable proposals on a
> real stall and was acted on 0 times; closer-core and opener-core already re-brief and rotate
> stalled agents. Off: the sweep's role calls and corpus rows (`ORCH_REDIRECT_SWEEP_RECORD_CORPUS`
> defaults to 0) and the apply bootstrap (`ORCH_REDIRECT_APPLY_BOOTSTRAP` defaults to 0); ledger rows
> `role-redirect` and `redirect-apply-bootstrap` are retired by `capabilities.DECLARED_RETIREMENTS`, so
> the value-chain monitor skips them and the weekly switch review no longer asks to re-arm the apply
> switch. Kept: the hourly watch sweep (`redirect-sweep.json` `actionable_count` is the stall-demand
> record), the role code, the shadow corpus and every Brain run.
>
> **Restore (for any of the four rows retired on 2026-11-28; do NOT `git revert` the whole change).**
> A full revert also removes `capabilities._reseed_revived_gate`, and without it the revival of an
> expiry-cleared gate row such as `redirect-apply-bootstrap` fails with "gated capability missing
> next_transition". Instead, per row: (1) delete its entry from `capabilities.DECLARED_RETIREMENTS`;
> (2) re-arm its switch: `ORCH_REDIRECT_SWEEP_RECORD_CORPUS` / `ORCH_REDIRECT_APPLY_BOOTSTRAP` default
> back to `1` in `orchestrate.sh`, `"prompt"` back in `roles.DISPATCH_ROLES`, or for the decomposer its
> matcher and branch in `roles.activate_dispatch_roles` plus the role call in
> `redirect_plan` restored from the pre-retirement versions of those functions; (3) run
> `capabilities.py transition --name <id> --to observed --reason ... --evidence-ref ...`. The rows were
> retired by decision, so `renew` refuses them and auto-renewal never revives them; the evidenced
> transition is their one way back. For a gate row missing its expiry or `next_transition`, the
> transition re-seeds what gate registration seeds (a fresh 90-day expiry and activation deadline,
> `next_transition: retired`) and records them on the event; without an evidence ref it is refused.
> The next load lifts the row to its declared status. `tests/test_retire_redirect_decomposer.py`
> runs exactly steps (1) and (3) on an expiry-retired `redirect-apply-bootstrap`. The text below is
> history.

The highest-value autonomy gap is closed-loop monitor→redirect: `ORCHESTRATOR.md` names redirect "your
defining skill / the thing a deterministic dispatcher cannot do," its absence compounds (a drifting
unattended agent isn't caught until a bad outcome hours later), and the scaffolding already existed
(`watch.py` → `policy_decision` + `redirect_plan.py` dry-run/apply). So redirect is the first amber box.

- **Contract.** Input `{report (a watch.py report), acceptance_criteria[, attempt_history]}` →
  `{action ∈ wait|collect|inspect|redirect|decompose, reason, confidence, corrected_prompt, switch_agent}`.
- **Routing.** `route_as="review"` (prior only), `eligible_backends={gemini, codex, cursor, claude, muse}`,
  claude reserved.
- **Shadow only — never mutates.** It proposes into `redirect_plan.plan()` by injecting its decision as
  `report["policy_decision"]` and passing its authored prompt via the new `prompt_override` param. The
  existing `redirect_plan.py --apply --confirm-target` remains the **single human/seat-gated mutation
  path**. An invalid proposal is rejected and falls back to the deterministic `redirect_policy.decide`
  baseline.
- **Rollout discipline (do not skip).** advisor → measure proposal quality vs. outcomes → *only then*
  autonomous action. `redirect_shadow.py` is the measurement layer: it records real RedirectAgent
  proposals against the deterministic baseline, links accepted/applied advice to downstream outcomes, and
  reports `ready_for_supervised_apply`. Historical keepalive-shadow rows may identify replay candidates,
  but are not proposal evidence until rerun as fresh/blinded RedirectAgent proposals and outcome-linked.
  This is the same shadow → supervised → live ramp used for cron activation. The diagram shows the target
  architecture; the amber boxes light up one at a time, redirect first.

### CLI

```bash
python3 src/roles.py --selftest                       # offline contract checks
python3 src/roles.py route --role redirect            # show the router-chosen backend
python3 src/roles.py redirect --report-json r.json --ac "<acceptance criteria>" \
    [--proposal-json p.json]   # replay a captured proposal (offline)
python3 src/roles.py redirect --report-json r.json --ac "..." --dispatch   # live offload to the backend
python3 src/redirect_shadow.py record --report-json r.json --ac "..." --dispatch
python3 src/redirect_shadow.py summarize
python3 src/redirect_shadow.py historical-candidates
python3 src/redirect_shadow.py link-outcome --role-run-id RID --influenced-run-id DOWNSTREAM_RID
python3 src/roles.py link-outcome --role-run-id RID --influenced-run-id DOWNSTREAM_RID
```

All `redirect` invocations print a dry-run plan and a SHADOW banner; none mutate state. Live dispatches
also return `role_run_id` plus the backend offload `run_id`, and an accepted proposal's plan carries that
id on its `delegate-retry` argv (`--influenced-by-role-run-id`) so the downstream run stamps itself.

**Applying is machine-authorised, not reviewed** (`redirect_apply.py`, 2026-08-21). `redirect_plan.apply_plan`
had no caller at all, and the Stage-2 gate that would authorise one (`ready_for_supervised_apply`) counts
only *applied* advice — `join_role_to_outcome` returns `synced=False` for unaccepted links and historical
replay links are deliberately `not_role_learning=True` — so the gate required ten applied outcomes before
anything could apply. `redirect_apply.py` breaks that deadlock at both ends: `link_applied_outcomes()`
turns each applied redirect's own influence edge into the corpus link automatically, and a default-OFF,
self-disabling bootstrap (`ORCH_REDIRECT_APPLY_BOOTSTRAP`) applies at most one authorised plan per day.
Authorisation is a pure function of recorded state — prior lane shown not live, no foreign claim, lineage
stamp present, gate deficit still open, per-target and per-day bounds — never an owner review queue.
Liveness is three-valued: a keepalive lane has no pid, so it counts as not live only when the supervisor
itself reports it stalled or exited, and UNKNOWN is a refusal (until 2026-10-02 a missing pid read as
dead). The lane facts are one function, applied by a free screen before the role is paid and by
`authorize()` after, over the keepalive supervisor's latest stage-2 plan rather than every report file
it ever wrote; each run reports offloads spent beside the candidates that could still be authorised.
The supervisor's planner applies the same function before it counts a candidate as needing a Stage-2
recording. A refused lane is listed with the screen's reasons instead, so the dashboard's recording
warn counts only candidates the bootstrap can drain (until 2026-10-02 it also counted every lane the
screen refuses, which only a manual offload could clear).

Stage-2 disagreement credit compares the applied plan's action and named worker with the baseline;
the raw proposal-action disagreement stays available for historical analysis. Only accepted, synced
outcome links earn this credit. A bad outcome-link row appends its failure to the existing corpus and
does not hide later rows; the linker reports both linked and failed counts. Once the unchanged
20-proposal / 10-synced-outcome / 3-disagreement gate opens, the supervisor writes
`supervised-apply-plan.json` for the next eligible stalled candidate with worker capacity and records
a success heartbeat for producing that artifact. This is a baseline dry-run preview, not a new role
verdict or permission to execute; live apply remains off. With no safe candidate, the report says why
no plan was written. `redirect_apply.py --replay-stalls tests/fixtures/redirect_stalls` exercises the
auth, exited and drift fixtures through offline proposal, named-worker plan and flag-off authorization,
without recording role outcomes or dispatching workers.

## PromptAgent — the second role (built 2026-06-20, retired 2026-11-28)

> **Retired 2026-11-28 (owner decision, by a pre-committed replay test).** On the 31 hard cases the
> opener could not reformat, the role's bodies passed the fleet validator first try 8/31 (18/31 even
> with its JSON parser fixed) against a pass bar of 22/31, and lost 656 facts against the opener's 314
> across all 87 items. The repo-review uploader allows whitespace changes only and rejected all 8 role
> bodies on 11-21, and the dispatch hook never matched an opener start. Off: `roles.DISPATCH_ROLES` is
> now empty, so the dispatch seam selects, routes and records nothing; ledger row `role-prompt` is
> retired by `capabilities.DECLARED_RETIREMENTS`, so the advisor never offers it and the value-chain
> monitor skips it (its `INPUT_FLAGS`/`SITUATION_QUERIES` entries are gone). The Workflows uploader's
> `author_issue_batch` binding lives in that repo and is not changed here. Known defect, not fixed
> because the role is retired: `roles._parse_json` applies its fence regex to the whole reply, so any
> reply whose body contains a code block is lost (30 of 87 in the replay). Kept: `run_prompt_agent`,
> the `prompt --batch` CLI for hand use, and every past run. Restore: follow the restore steps in the
> RedirectAgent note (delete the `DECLARED_RETIREMENTS` entry, put `"prompt"` back in
> `DISPATCH_ROLES`, run the evidenced transition), not a full revert. The text below is history.

PromptAgent upgrades generic delegation templates without changing deterministic selection. It turns
`{target, goal, task_type, lane, context}` into a strict JSON prompt proposal containing a standalone
`scoped_prompt`, `definition_of_done`, acceptance criteria, validation, expected paths, out-of-scope
boundaries, risks, and confidence.

- **Routing.** `route_as="implement"` (prior only), `eligible_backends={gemini, codex, cursor, claude, vibe, muse}`,
  claude reserved by default through `route_role()`.
- **Shadow only — never delegates.** It returns a dispatch-ready prompt string for the orchestrator to
  inspect. It does not call `dispatcher.delegate`, write claims, label PRs, create branches, or open PRs.
- **Rail preservation.** The output `task_type` must match the deterministic rail-selected input
  `task_type`; PromptAgent may not reclassify work or replace `router.select_agent`.
- **Validation.** The role rejects missing DoD/AC/validation, task-type mismatch, agent persona leakage, and
  duplicated repo-playbook text because dispatcher injects persona and approved repo context.

### CLI

```bash
python3 src/roles.py route --role prompt
python3 src/roles.py prompt --target owner/repo#N --goal "..." --task-type implement \
  --target-detail "issue body or PR context" [--proposal-json p.json]
python3 src/roles.py prompt --target owner/repo#N --goal "..." --task-type implement --dispatch
```

## DecomposerAgent — the third role (built 2026-06-20, retired 2026-11-28)

> **Retired 2026-11-28 (owner decision).** Its dispatch matcher needed `task_type == "epic"`, which no
> lane produces: 0 matches in 2,003 selector events since 2026-07-10, about 30 no-op `not_epic` events
> a day, 0 lane invocations and 0 acted on. Measured from the situation, size moves first-pass success
> about 10 points only at 9+ tasks, and closer-core's reactive split delivered 14 of 14 of those chains.
> Off: `roles.DISPATCH_ROLES` is empty, so the dispatch seam selects, routes and records nothing.
> A redirect `decompose` verdict keeps the deterministic 2–3 slice brief and records
> `redirect_plan.DECOMPOSER_RETIRED_REASON`. The weekly `issue_size_quality` collection that existed
> only to decide this role is gone from `switch_review`. Ledger row `role-decomposer` is retired by
> `capabilities.DECLARED_RETIREMENTS`. Kept:
> `run_decomposer_agent`, `epic_lane.py`, `issue_size_quality.py` (by hand) and every past run. Restore:
> follow the restore steps in the RedirectAgent note, not a full revert. The text below is history.

DecomposerAgent upgrades the epic planning lane into a callable role. It turns a large/vague goal into an
`epic_lane.py` plan: epic metadata, dispatchable subtasks, dependencies, integration order, final
verification, and re-decomposition triggers.

- **Routing.** `route_as="epic"` (prior only), `eligible_backends={gemini, codex, cursor, vibe}`,
  matching the existing epic-lane prior while learning `role:decomposer` separately.
- **Shadow only — never dispatches.** It returns validated `dispatch_prompts` for the orchestrator to
  inspect. It does not call `dispatcher.delegate`, write claims, label PRs, create branches, or open PRs.
- **Validation.** The role reuses `epic_lane.validate_plan()` and `epic_lane.build_dispatch_prompts()` so
  the CLI lane and role lane cannot drift. Invalid proposals fall back to the deterministic planner prompt
  only; no dummy dispatchable plan is emitted.

### CLI

```bash
python3 src/roles.py route --role decomposer
python3 src/roles.py decompose --goal "..." --repo owner/repo --target owner/repo#N \
  [--subtask-count 3] [--proposal-json plan.json]
python3 src/roles.py decompose --goal "..." --repo owner/repo --dispatch
```

## TriageAgent — the fourth role (built 2026-06-20)

TriageAgent upgrades the backlog worth-it pass into a callable role. It turns a discovered backlog snapshot
into advisory recommendations: work now, defer, needs scope, skip, monitor, and optional logical batches.

- **Routing.** `route_as="review"` (prior only), `eligible_backends={cursor, vibe, gemini, codex, claude, muse}`,
  with claude reserved by default through `route_role()`.
- **Shadow only — never selects workers or mutates backlog state.** It does not call `router.select_agent`,
  `dispatcher.delegate`, claims, label mutation, branch creation, or PR actions. Router capacity, claims,
  task type, lane, and worker selection remain deterministic rails.
- **Validation.** The role requires exactly one recommendation for each visible target, rejects unknown or
  duplicate targets, rejects unregistered batch IDs, forbids extra recommendation/batch keys that could
  smuggle worker selection or task reclassification, and falls back to deterministic backlog order when a
  proposal is invalid.
- **Input quality.** `backlog.py` now retains issue/PR `body` text so triage can judge underspecification
  from more than titles and labels.

### CLI

```bash
python3 src/roles.py route --role triage
python3 src/roles.py triage --backlog-json ~/.codex/handoff/backlog.json [--proposal-json triage.json]
python3 src/roles.py triage --backlog-json ~/.codex/handoff/backlog.json --dispatch
```

### Opener candidate shadow (issue #433)

The existing TriageAgent is also called by `triage_shadow.py` once per active
cycle, independently of the worker dispatch flag. Its snapshot is read from the
opener's priority searches and filtered through current scoped holds and open
PR linkage. The deterministic priority/oldest pick is recorded beside the
advisory top three in `capability-program/triage-shadow.jsonl`. The existing
dispatch-loop role invocation is disabled for that process to prevent paying
for two snapshots. `ORCH_TRIAGE_SHADOW=0` restores the prior caller alone.

The comparison is an observational feedback surface, never an acceptance or
worker-selection edge. Switch review consumes it with separate known outcome
denominators; replay and provider failure cannot produce production evidence.
`outcomes.backfill_triage_disagreements` uses the existing attribution resolvers
and Brain tables, records `source=backfill`, and grades rejected edges without
changing their accepted bit or assigning a counterfactual verdict to the role.
Merge evidence retains pending durability until the usual sweep judges it.
No new role, routing algorithm, learning store or deployment path is introduced.

Issue #583 extends this same shadow: valid live cycles atomically publish
`triage-ranking.json`. `triage_shadow.py --consume --candidates <targets.json>`
can reorder the caller-filtered targets only with `ORCH_TRIAGE_CONSUME=1`, at
least 20 valid live cycles, and a ranking no older than 7200 seconds. Unknown,
expired and disabled input retains rule order; unranked current targets remain
visible. Selection by the deterministic router is unchanged. The flag defaults
off; this repository change does not wire or activate the external opener call.
`triage-consumed.jsonl` records the pick and capability version; `--backfill`
links the first subsequent non-role run only after its completion event exists,
using the existing version-exact Brain consumption API. That run is on the pick
itself or, because the opener's work is recorded on the pull request it opens, on
the first pull request that covers the pick (`outcomes.first_run_for_pick`, deciding
"covers" with `backlog._pr_issue_refs`; one REST read per pull request, at most 20
per call, answers remembered in `triage-pr-covers.jsonl`). No subsequent run after
48 hours records `not_followed` without an edge, but only when every candidate
pull request was read; one that could not be read, or that the bound left unread,
stays pending and then records `unresolved` (`pr_read_failed`, `reads_pending`).
Incomplete runs stay pending.
Switch review prints consumed/followed/not-followed/open and rule agreement.
After merge and manual sync, the program's 2026-10-20/2026-11-03 check owns the
bounded live-consumption experiment; fixture edges are not production outcomes.

## AdjudicatorAgent — the fifth role (built 2026-06-20)

AdjudicatorAgent upgrades disputed-reviewer handling into a callable role. It reviews one blocker/veto
against supplied ground-truth evidence and advises whether to uphold it, reject it, or gather more
evidence.

- **Routing.** `route_as="review"` (prior only; since 2026-11-28 its learned weights too),
  `eligible_backends={gemini, codex, claude, muse, cursor}` (cursor on probation since 2026-11-28; see
  "Judge seats"). Claude is reserved by default through `route_role()`, so routine shadow adjudication
  starts with Gemini/Codex.
- **Shadow only — never emits terminal verifier verdicts or mutates.** It does not produce `PASS`, `FAIL`,
  `BLOCKED`, or `verifier_verdict`, and it does not call merge/label/claim/delegate paths.
- **Rail preservation.** `runtime_ac_panel.adjudicate_panel()` and `adversarial.aggregate_veto()` remain the
  deterministic aggregation math. Automated gate failures still block through the gate/merge rails; an
  adjudicator recommendation is evidence for the orchestrator/human to inspect, not an override.
- **Validation.** The role rejects terminal/mutating keys, requires cited ground-truth refs when upholding
  or rejecting a blocker, requires evidence gaps for `needs_more_evidence`, and rejects next steps that ask
  for mutating execution.

The `adjudicator_retro` rail reads persisted verifier/merge-disposition disputes from the Brain,
requires the trusted merge-bound verifier comment plus diff summary and exact-head gate runs,
and calls the existing router-selected role in bounded, resumable shadow batches. Each role run
is tagged `source=retrospective`; no outcome is created or modified and no verdict is applied.
The report at `$ORCH_STATE_DIR/capability-program/adjudicator-retro.json` grades advice only
against post-detection durability evidence, compares it with the merged-PASS baseline, and names
unmeasured costs. The closer-lane advisor offers this role only when the caller's recorded
`verifier_verdict` and `merge_disposition` disagree; missing facts withhold the offer. Weekly switch
review consumes the saved report and prints its case, agreement, disagreement and cost counts, and
the number of saved rows still awaiting a retry (`retry pending`, 0 when drained, UNKNOWN for a report
that predates the field), then `advice graded N (agree A, disagree D)`: the model's committed decisions on
complete packets that have later truth, counted from the decision itself because the role replaces every
retrospective-source decision with `needs_more_evidence`, so the strict `graded` cannot move (UNKNOWN when
neither the summary nor the rows can give it). Under `--retry` the dispatch limit is spent on those rows before any newer
unsaved dispute (`attempt_order`). A linked issue's acceptance criteria enter the packet only if its
body was not edited after the merge, read from the issue's `lastEditedAt`; GitHub's `updatedAt` moves
on every comment, label and reopen, and refused criteria whose text never changed. A packet left
without criteria stays metadata-only and is never graded. A diff line over 4096 bytes is shortened to
its head and listed in `diff_patch.shortened_lines`, so one generated line (a bookkeeping file's growing
note) cannot clip the whole patch; a patch still over 256000 bytes after that is clipped and, like a
packet with no criteria, stays metadata-only.
This extends the existing role and reporting rails; it does not re-enable tick adjudication. Native CLI terminal token usage is retained
through the existing role record as ledger effort, never complete-source dollars.
Shadow reports label measured, imputed and unmeasured attempts separately on
`feedback.COST_SCALE`. Imputation uses eligible complete-source agent means or
the global median under the existing coverage/plausibility guards; without a
pool the report names UNMEASURED. Estimates never become measured Brain costs,
and late native session receipts replace report estimates without redispatch.

Its separate `--collect-case` rail reads only local evaluated-revision Git blobs. Explicit
`git-path:` acceptance locations use the same bounded literal-path reader as source files,
with lazy fetching and replacement objects disabled. Complete collection covers only the supplied
inventory; inventory exhaustiveness and semantic acceptance remain unverified. Collection never
promotes a shadow packet, writes the Brain, or dispatches adjudication.
The explicit `--prepare-collected-case` extension recollects those same immutable inputs and
places their complete typed contents inside the existing role case's ground-truth field.
It refuses incomplete inventories, existing outputs and oversized whole packets without truncation.
The existing retrospective evidence floor stays in force; this is transport to the existing role,
not semantic admission or a new role/feedback surface. Preparation never dispatches.

The explicit `--judge-collected-case` seam extends this same collection rail. It freshly
collects an exact first-parent squash diff, requires the declared and saved inventories to
match the entire Git diff, and includes before/after regular blobs for modifications. Full
saved criterion text, its body digest, target/head snapshot and ordered artifact-or-owned-UNKNOWN
mappings accompany the contents. Unsupported changes, incomplete collection and oversized
complete prompts fail closed. The collector issues an opaque, digest-bound in-process case to
the existing role; serialized JSON, copied flags and caller-created objects cannot issue one.
Qualified input permits shadow semantic judgment only. Retrospective isolation and source
tagging remain in force, while snapshot authenticity, external exhaustiveness, native cost and
later truth stay independently unverified. Persisted reports retain their evidence floor:
neither this input nor its serialized result authenticates a historical native execution or
changes historical NON_PASS. Default invocation is a dry run; only explicit `--dispatch` calls
the existing role backend and records its native role receipt. This creates no role or ledger.

Native original-case retry uses a separate private SQLite receipt journal, never the persisted
report JSON, as its trust boundary. The journal reserves one `(original case, substantive evidence
revision)` before provider dispatch and commits the raw response, backend ID, usage and error
before JSON parsing, Brain telemetry, cost refresh or a success event. A trusted dispatcher
start callback changes the pre-invocation `reserved` state to `in_flight` with its backend ID
immediately before process invocation. Only an unstarted `reserved` row can be released after
a routing/preflight refusal; missing raw evidence after the start boundary remains
`in_flight UNKNOWN` and blocks automatic redispatch. Validation requires exactly one persisted
raw receipt. This is deliberately not an exactly-once
claim across the provider boundary. The original report is immutable input and any native result
is a separately created projection bound to its source hash, original case ID and full retained
paid-attempt lineage. Restart admission requires both the journal's trusted record and a freshly
issued in-process collected case; copied JSON fields, packet hashes and `persisted_admission`
cannot authenticate it. The spend revision excludes administrative owner/action/order wording
while retaining collected bytes, coverage and UNKNOWN references. Native admission still does not
grade a case without independently established later truth.

The native caller supplies the receipt callback to `dispatcher.offload` itself. It runs after
the isolated provider invocation returns, before dispatcher completion, cost and Brain effects;
callback failure aborts completion and leaves the unresolved reservation UNKNOWN. Provider-owned
agy logs are scrubbed in callback cleanup even when persistence or interruption raises. Native calls
explicitly disable the dispatcher's automatic network retry, so one reservation covers one
invocation. Other offload callers retain their existing retry policy. A returned malformed
proposal is recorded as a consumed validation outcome, not an unresolved provider invocation:
the same evidence revision cannot spend again, while a genuinely new revision remains eligible.
The native projection is separate from canonical cohort publication; native summary values do
not satisfy the original canonical graded-count acceptance by themselves.

Canonical native publication rebuilds every admitted original from the immutable cohort, fresh
collector capabilities, and the producer journal while holding the existing publication lock.
It checks source, journal and canonical generations before atomic replacement. Ordinary
`summary.graded` then describes authenticated distinct original cases; the original summary,
primary records and paid histories remain separately retained. All old and new backend IDs
contribute once to cost coverage, with measured, imputed and UNKNOWN amounts kept distinct.
Generic retrospective run/persistence refuses to overwrite this native publication.

A reviewed exact-revision execution-replay producer may add fresh control evidence to a
collected case. It runs a fixed registered runner in a private immutable checkout, observes
all named baseline/assertion-failure/restoration phases and issues an opaque digest-checked
receipt. Serialized receipts cannot issue authority. Raw output and execution time remain
visible; the spending revision excludes timestamps, temporary paths and equivalent output
noise. Fresh replay does not establish historical native execution, and cannot select a
provider decision, alter later truth, or grant a grade on its own.


### CLI

```bash
python3 src/roles.py route --role adjudicator
python3 src/roles.py adjudicate --case-json case.json [--proposal-json adjudication.json]
python3 src/roles.py adjudicate --case-json case.json --dispatch
python3 src/adjudicator_retro.py --dispatch --limit 5 [--timeout SECONDS]  # resume shadow evidence; --retry retries failed cases; --timeout is the per-dispatch budget (default: the role's own)
```

### Prompt authoring output contracts

`run_prompt_agent(output="dispatch_prompt")` preserves the worker finish contract.
`output="issue_body"` instead validates Why, checkbox Tasks, Acceptance Criteria and Non-Goals.
`run_prompt_batch` chooses one backend for a batch, then records each item as a separate role run
with a shared `batch_id`; proposal validity and downstream outcomes remain per item.
`python3 src/roles.py prompt --batch items.json --output issue_body --dispatch --output-dir bodies`
exports valid Markdown files and a manifest containing role-run IDs and all validator verdicts.
Each manifest item also names `failed_body_file` and `raw_output_file` (or `null`):
failed items retain any authored body as `NNN.failed.md` and any raw backend output as
`NNN.raw.txt`, including bodies withheld after role-recording failure. These evidence files
preserve the text exactly and are never published as the valid-only `NNN.md`. A rejected
proposal survives validation in the item result as `rejected_proposal`; the validator and
role-run admission rules are unchanged. Valid items have `null` in both evidence-file fields.
This extends the existing PromptAgent role with explicit batch-authoring bindings at
`research-program` and `repo-audit:phase-4`. Automatic dispatch roles remain shadow-gated;
these bindings do not enable autonomous dispatch.

### Redirect routing and provenance (issue #424)

Unset/`auto` sweep backends let `route_role("redirect")` select the judgment backend.
Explicit backends remain overrides. A redirect/decompose proposal lacking a worker uses
`router.select_agent(task_type or "implement")`, excluding reserve and backup seats:
`implement` is a task prior, not a registered role. The plan records `agent_source=router`.
No available worker produces a named error and inspection-only commands; direct plan
construction refuses a missing or placeholder agent. Watch classification retains its
recommendation while withholding apply commands until a real worker is selected.
Role-run Brain metadata retains caller `source` and `report_state`, distinguishing
real sweep stalls, live dispatch and historical replay without changing apply authority.

Local `dispatcher.delegate` records a delivery-lane invocation only after its worker
starts: `testgen` → `testgen-lane`, `codemod` → `codemod-campaign`, and
`cross_repo` → `cross-repo-coordination`. The same lane tag travels through the
existing Brain run and versioned influence edge. Standalone delegates are observed
even outside an active tick; prompt construction and dry-run plans only match
work, and refused/unbuildable delegates never count as invocations. This credits
a started worker, not a successful outcome; outcomes keep their durability gates.

### Explicit codemod campaign input (issue #435)

The existing codemod rail can file validated per-repo add-only ignore work orders.
The range rollout rail accepts only that campaign's persisted, freshly revalidated targets,
with scoped/owned and linked-PR exclusions; foreign router assignments are refused.
Its three apply/window controls remain unchanged. Worker assignments carry the actual
work order and existing codemod/range capability tags. A capability-program projection
reports target PR heads/merges and attributed Brain durability/cost, preserving UNKNOWN.
No role, stage, learning store or recurring dispatch policy is added. The diagram's
backlog rail also represents this exact campaign input.

Research intake recovery (#569) reuses dispatcher ownership policy at discovery, scheduler selection and launch. Full issue/PR pages are incomplete and fail closed; feed timestamps must be finite, nonnegative and not future dated. Shadow intake and both existing launch gates remain unchanged.

### Delegated PR review loop (#671)

The delegate persists its opt-in and stable root run identity before launching a writer; a failed
write refuses launch. `merge_guard.guarded_merge` reads that same Brain evidence before review
hooks and again immediately before merging. A pending loop, wrong PR, changed head, newer refusal
or live local claim blocks only that target, including when GitHub status publication failed.
Ordinary runs without the opt-in retain the existing gates; no lifecycle state or model pin changes.

`dispatcher.py delegate --review-loop` adds an exact-head advisory checkpoint after the original
writer has terminal evidence and its claim is released. The checkpoint reads the current GitHub
head and all-head native reservations before each re-dispatch; a queued or absent child is still an
incumbent until its recorded attempt has terminal evidence. A reviewer must be from a configured,
available provider family different from the implementer; an unknown family or unavailable seat
fails closed. `FIX-FIRST` carries the review text verbatim as untrusted evidence to the same
implementer and permits three review rounds, therefore no more than two re-dispatches, checking
writer terminality again before each review. Pending, unavailable, failed, or exhausted reviews are
not merge-eligible; only the advisory `MERGE-WHEN-GREEN` result returns the PR to ordinary checks.
The loop never merges, changes claims, or treats an after-merge delegate smoke as this evidence.


Consumer admission deadlines use the first invocation's fixed 14-day interval. The value-chain
monitor supplies the same accepted, non-counterfactual edge classifier through
`acted_on_window_index`; its weekly 90-day rolling view remains separate. A late first action
cannot repair a missed admission deadline, and timely evidence remains creditable after it leaves
the weekly view. Missing Brain evidence remains unmeasured. Reads are cached per Brain path,
hour, and first-invocation binding; this change does not activate the installed mirror.

Native wrapper capability: `closer_native_observer.py` implements the separately versioned native-handoff mechanism, with canonical configured pause policy, owned-process observations, signed durable worker handoffs, and no-effect qualification. It never substitutes wrapper provenance for Desktop scheduler events. The preview exporter and deployment contract are documented in `docs/CLOSER_NATIVE_HANDOFF.md`. Exact admitted-domain continuation retains global stop and acceptance as false.

### Verification events and native control IO

Initial and repaired verification use the same Workflows collector, input screen,
configured evaluator and result publisher. `verification_events.py` binds immutable
delivery code, authentic original requirements and material evidence; explicit
linked repair ancestry supplies later delivery code. Exact duplicate events are
suppressed, while known no-evaluation failures may retry without inventing material
progress. Original verdicts remain immutable; `verifier_evidence.py` imports the
complete authenticated causal ancestry atomically and projects the latest applicable
result to current status. Pending, incomplete, conflicting or malformed events cannot
restore an older PASS. The existing acceptance and revision-bound closure guards
remain authoritative.

The Node test inventory retains the existing execution owners. Verification
shards record each pytest bridge once. The dedicated GitHub Gate jobs execute
their Node suites, and the standalone local verifier also runs those suites.
Standalone witnesses remain available by file through `node --test`; they keep
their independent prerequisites and do not run automatically in pytest shards.

Registered deterministic native merge/verification callbacks use IO capacity in both
schedulers and scoped resource admission. Verification dispatch collects bound core
information and preserves valid retained progress without downloading optional
archives or requiring a product checkout or model profile. Model work still needs
its existing qualified profile and physical workspace. A signed invocation-local
control-plane-only report grants no model capacity. Exact pending execution recovery
requires a terminal attempt, complete authenticated jobs and skipped evaluator proof;
uncertain execution remains scoped recovery. Existing operation receipts prevent
repeating accepted requests. Request deadlines bound attribution/reservation locks,
without clearing holders or changing concurrent reservation accounting. See
`docs/CLOSER_EVIDENCE_RECOVERY.md` for the producer/consumer rollout contract.
