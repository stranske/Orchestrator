# Archived ARCHITECTURE.md history (2026-12-24)

Retired sections and dated design history moved out of [`ARCHITECTURE.md`](../../ARCHITECTURE.md)
for issue #1990. Kept verbatim for provenance, caller inventories, and restore procedures.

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
[the closer evidence recovery contract](closer/CLOSER_EVIDENCE_RECOVERY.md). This adds no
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
[the campaign contract](closer/CLOSER_CAMPAIGN.md).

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


See [the operating contract](closer/CLOSER_DISPATCHER.md) for trusted disposition input,
resource bounds, recovery and separate operational acceptance.

### Retired closer entry-point caller inventory (2026-11-21)

The legacy `src/closer_*.py` modules were retired in `0ff92fe3` (#1114) and `bc077c6f`, leaving
`closer-core` outside this tree and `src/closer_csv_completion.py` as the only remaining
`src/closer_*.py` module (active `feature_goals.py` completion reader). See the [closer archive](closer/README.md)
for the retired contracts. The tracked script dispositions after
inventorying all repository callers (`src/`, `scripts/`, `tests/`, `.github/`, `config/`) are:

| Entry point | Callers in repo | Dependency status after `src/closer_*.py` removal | Disposition |
|---|---|---|---|
| `scripts/install_closer_dispatcher.py` | `tests/test_install_closer_dispatcher.py` (sharded), operator dry-run/apply CLI | Reads the [archived dispatcher policy](closer/closer-dispatcher-policy.md). `--apply` requires host mirror `closer_dispatcher.py` (retired from `src/`) | **Retained & repaired:** reaches `--help` and default dry-run with zero writes; `--apply` validates every prerequisite (sources, renderers, opener TOML, mirror `closer_dispatcher.py`) and fails cleanly **before** creating `.install-closer-dispatcher.lock` or any backup. |
| `scripts/install_closer_campaign_hook.py` | `tests/test_closer_campaign_hook_loader.py` (sharded), `ARCHITECTURE.md` | Deferred `check_manifest()` imports removed `closer_campaign` | **Retained & repaired:** reaches `--help` and `--dry-run` with zero writes; non-dry-run CLI catches missing retired `closer_campaign` and exits cleanly **before** writing `--out` while preserving compatibility when a validator module is supplied. |
| `scripts/stage_reviewed_repo_publisher_exclusion.py`, `scripts/apply_reviewed_repo_publisher_exclusion_stage.py` | `tests/test_reviewed_repo_publisher_exclusion_stage.py` (sharded) | Self-contained stdlib; no `src/closer_*.py` dependency | **Active delivery continuity — retained unchanged.** |
| `scripts/closer_host_restore.py` | None (historical doc/fixtures only) | Imported deleted `src/closer_host_restore_contract.py` (`bc077c6f`) | **Retired & removed** (caller-free). |
| `scripts/closer_publisher_package.py` | None (historical doc only) | Imported deleted `src/closer_publisher_closure.py` (`bc077c6f`) | **Retired & removed** (caller-free). |
| `scripts/measure_closer_acceptance.py` | None (historical `artifacts/category46/` only) | Imported deleted `src/closer_stage_feedback.py` (`bc077c6f`) | **Retired & removed** (caller-free). |
| `scripts/render_closer_admission_hook.py` | None (historical [delivery continuity contract](closer/closer-delivery-continuity.md) only; active publisher exclusion does not call it) | Companion renderer for deleted `src/closer_admission_continuity.py` (`0ff92fe3`) | **Retired & removed** (caller-free). |
| `scripts/render_closer_native_entry.py` | None (historical doc only) | Imported deleted `src/closer_native_observer.py` (`bc077c6f`) | **Retired & removed** (caller-free). |
| `scripts/render_closer_native_hooks.py` | None (historical docs only) | Required deleted `src/closer_native_lease.py` and `closer_dispatcher.py` (`bc077c6f`) | **Retired & removed** (caller-free). |

No stage, component, rail/role classification, or feedback surface moved; `orchestrator-loop.svg` is unchanged.

## Retired tick and hook design notes (2026-12-16 and 2026-12-23)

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
codemod-campaign, epic-decomposition, cross-repo-coordination), so the lane does not re-offer them
there. An opener journal older than 2 h or unreadable is a named block (counts `None`, never 0),
and the preview prints `opener_range_population`, `opener_owned` and `drainable` together. On the
day it shipped those read 17, 17 and 0: the opener started every range record itself, so the lane's
drainable set is the overflow the opener judges but cannot start (a full cap), which was empty. The
flag defaults on in `orchestrate.sh`; the July trial window that reverted it is removed. This is a
new read edge into an existing rail; selection stays with the router.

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
merge delay added) is what the arm waits on. Kill switches: `ORCH_RUN_RUNTIME_AC=0` or
`ORCH_RUNTIME_AC_PREMERGE=0` here, `runtime_ac_premerge_max_wait_s: 0` in closer-core's config;
closer-core is inert until the mirror has `premerge_status` and `CLOSER_PRE_MERGE_HOOK`.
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
