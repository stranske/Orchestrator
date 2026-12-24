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

