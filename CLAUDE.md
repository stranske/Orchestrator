# CLAUDE.md — Orchestrator agent rules

> **Local vs public.** This repository is the TOOL: generic capabilities, gates and tests. This
> instance's EVIDENCE is not committed — the failure history, spend calibration and attention-budget
> figures live in `LOCAL_POLICY.md`, `CAPABILITY_USEFULNESS.md`, `*.local.md` and
> `Code/Audits/Orchestrator/`, all gitignored and available only on the owner's machine (not in a
> fresh clone). Where a rule below cites a figure, read it from
> `LOCAL_POLICY.md` (owner's machine only). Runtime state and durable evidence live OUTSIDE the tree, behind two variables:
> `$ORCH_LOCAL_RUNTIME` (the Brain, the capability ledger, and the **improvement log** — reached with
> `improvement_log.py`, never by path) and `$ORCH_STATE_DIR` (the audit cache, cadence stamps,
> monitors, worktrees). Both default to `~/.codex/orchestrator` (available only on the owner's
> machine), so a second instance needs different values and no code change.
>
> **Gitignored is not the same as machine-local, and confusing the two hid a rule from its own
> workers.** A gitignored file does not exist in a git WORKTREE, and agents work in worktrees — so
> the improvement log, which §0 and §5 both require, was unreachable by every worker those rules
> bind. Evidence that agents must READ belongs outside the tree behind an accessor, not gitignored
> inside it. When you add such a thing, leave a tracked pointer naming the accessor.

Read `README.md` first for what this project is and its important functionality. The eleven core
product functions and their check commands are in [`docs/PRODUCT_CONTRACT.md`](docs/PRODUCT_CONTRACT.md).
This file is the rules for anyone (human or agent) *changing* it.

## Terminal merge invariant

Every repository-local terminal merge, including one requested by a successor task prompt, must use
`python3 src/merge_guard.py owner/repo#N --expected-head <sha> --confirm-merge`. Direct `gh pr merge`
or `gh pr merge --auto` is forbidden as a fallback. If the guard blocks, stop: do not bypass it. A `base:` block
(main moved since the PR's CI tested it) is the one the guard drains itself: it merges main into the branch;
wait for CI on the new head and re-run with that head. The
guard re-reads every GraphQL review-thread page, exact-head checks, and the seven-minute review floor
immediately before mutation, then pins the merge with `--match-head-commit`.

## −2. REQUIRED READING BEFORE ANY WORK HERE: `ARCHITECTURE.md`

**Read `ARCHITECTURE.md` and look at `orchestrator-loop.svg` before starting work in this tree — not
only before proposing a design change.** §5 below already makes them a contract you must UPDATE; this
rule makes them something you must READ first, because the doc defines the vocabulary every other
rule in this file uses, and reasoning about this system without it produces confident, wrong answers.
**The lanes outside this tree** (controller seats, opener-core, closer-core, sync-core, the local loop, holds,
model families) are summarised in `ARCHITECTURE.md`'s external-boundary section and described in full in the
owner's lane design document, `Audits/closer-lane-2026-11/design/lane-design.html` (+ `.pdf`) (available
only on the owner's machine, not in a fresh clone). Read both before reasoning about what the lanes do
when on the owner's machine; update both when a lane's design changes.

That has happened: a full session's work was planned and executed here while treating "capability" as
the system's core noun, when `ARCHITECTURE.md`'s taxonomy is rails / roles / delegated sub-agents /
gates / feedback surfaces — and "capability" is a different axis entirely.

**The vocabulary, so it stays regular:**

- **Rail** — deterministic code. Same inputs, same behaviour, no model call. `router` (selection),
  `claims`, `capacity`, `provision`, `dispatcher`, `adapters`, `feedback`, and the gates. Determinism
  is the safety/auditability property; it is why *selection stays a rail* (agentifying it would blur
  the credit assignment the learner depends on).
- **Role** — a slot where an LLM makes a judgment, behind a typed contract
  (`Role(name, route_as, eligible_backends, mode, build_prompt, validate)`) whose **model is
  swappable and router-chosen**. Redirect, decompose, triage, prompt-authoring, adjudication.
- **Capability** — **what a tool in the Orchestrator DOES.** This is the unit of accounting, and it
  is orthogonal to rail/role: rail-vs-role says how a thing is IMPLEMENTED, capability says what it
  is FOR. One capability routinely spans both (`adversarial-review` is role judgment invoked by a
  rail gate and recorded over a rail acceptance edge).
- **The admission parts are not the definition of a capability.** A caller, heartbeat, outcome path,
  fixture, kill switch, rollback, expiry, dedup finding and a surface that can offer it are the
  components that must be present for a capability to WORK WITH THIS SYSTEM — to be invocable,
  observable, findable and improvable. Do not describe a capability by its admission parts; describe
  it by what it does, then check the parts.

**Two kinds of capability, and their measurement stories differ — do not average across them:**

1. **Workflow capabilities** run implementation code when invoked (`testgen_lane.py`,
   `local_verify.py`, `runtime_ac_gate.py`, `partitioned_review.py`). Success is a definable
   condition, so effectiveness is a pass/fail rate on a stated task.
2. **Sub-agent capabilities** spin out a bounded, goal-scoped agent whose backend is router-chosen
   (the five `role-*` capabilities, `adversarial-review`, `ux_review`, `offload`). Effectiveness is
   **backend fit**, which needs arm + member identity — never collapse two same-agent arms back to
   the provider name, and never average a member into an ensemble verdict.

**Selection is offered, never mandated — so narrowing is the whole lever.** A capability is offered
to a calling agent that may legitimately have a better way to do the work. The design problem is
raising the odds the right one is chosen, and catalogue size is the dominant factor: published
measurements put selection accuracy at 84–95% for ~50 tools, 41–83% at 200, near zero at 740, with a
safe zone of 10–20 per reasoning context; RAG-MCP measured 13.62% with a full catalogue against
43.13% showing top-3-of-15. A 40-plus capability catalogue queried generically IS the 13.62% case.

Three layers, ordered by when each starts working — see `ARCHITECTURE.md` for the full treatment:

1. **`capability_advisor.SURFACE_BINDINGS`** — declared per surface, 3–7 entries, each carrying its
   reason. Works on day one with no classifier and no history. When adding or reviving a capability,
   say which surfaces bind it, or say why none does — **and this is now the ninth admission
   requirement, not advice**: `capability_admission.req_findable` fails a new capability that no
   surface can offer, distinguishing `bound_nowhere` from `bound_to_unconsulted_surface`, because the
   fixes differ. A binding is only half of it; `capability_advisor.CONSULT_SITES` declares which
   surfaces a caller actually NAMES, and a binding to a surface nobody consults is indistinguishable
   from no binding at all.
2. **`capability_propensity.rank`** — attaches measured usefulness to each offer and never reorders
   them (owner decision, 2026-12-23): what the task names comes first, then the declared order.
3. **`capability_advisor.learned_associations`** — corrects the table from observed use.

Two rules that keep layer 1 honest, and both are enforced by selftest:

- **Binding prioritises, never conceals.** Unbound capabilities are still returned, ranked after and
  flagged. A concealed capability can never be selected, so it can never earn the evidence that would
  bind it — the gate would starve its own drain.
- **The binding is DATA, not prose.** Never write a loop that edits an automation's or skill's prompt
  to increase selection. §1 makes the manual mirror sync the only circuit breaker between an agent's
  change and the dispatcher; a prompt-rewriting loop is a self-modifying dispatch path. Promote by
  writing a `binding_promotion` event instead, and gate promotion on an EXTERNAL signal (the surface
  did the work by hand; a post-hoc failure) never on the advisor's own naming — otherwise the loop
  ratchets toward invocation regardless of usefulness.

**The objective this work serves.** The point is not to maximise capability INVOCATIONS. It is to
turn a capability on, let it accomplish a stated task, and collect whether it accomplished it — so
the learner can rank capabilities by measured effectiveness and improve the ones that fail. Building
more measurement while producing zero completed, scored invocations is the failure mode this rule
exists to name; it has already consumed a session.

## −1. THIS IS A COMPONENT, NOT THE SYSTEM (read before any fleet-level claim)

**The Orchestrator is one part of a larger pipeline whose SYSTEM-OF-RECORD IS ELSEWHERE.** Every rule
below is about changing this tool. None of them tell you what the wider system is doing, and reading
only this file will make you confidently wrong about it — that has now happened.

**The pipeline, and where work actually comes from:**

1. Repo review (the `Workflows` repo) → human-decision packet → an **approved-issue queue** held by
   the steward repo. That queue, plus already-published open issues from prior cycles, is the
   origin of new work. **NOT** `status: ready` labels.
2. The **opener lane** (local automation, outside this tree) reads that queue and creates issues +
   draft PRs, under its own active-PR cap.
3. **Keepalive** (GitHub Actions, in `Workflows`) drives each PR: an `agent:*` label + green Gate +
   unchecked tasks → agent rounds until every acceptance criterion is checked, then it stands down.
4. The **closer lane** (local) drives merge → verify → close.

**What this tool's live role actually is.** The lanes consume it NARROWLY: `capacity.py` to choose
which agent gets an advisory review, and an `orchestrator_review` fallback path for reviews. Its own
`tick.py --active` applies `agent:*` labels and writes the dispatch heartbeat only when
`ORCH_DISPATCH_LANE=1` (`orchestrate.sh` defaults `ORCH_DISPATCH_LANE` to `0`: no claims, no heartbeat).
It is a capacity advisor, a review router and, when the dispatch lane is on, a keepalive driver — **it
is not the fleet's work-discovery engine**, and `backlog._is_ready()` is this tool's own private
discovery path, not the fleet's.

**"ORCHESTRATOR" IS AN OVERLOADED WORD HERE, AND THE COLLISION IS LOAD-BEARING.** The keepalive
contract doc in `Workflows` has a section titled *"Orchestrator Invariants"* — that means the GitHub
Actions concurrency/round orchestration (concurrency groups, run summaries, bail reasons). It is a
DIFFERENT SYSTEM from this repository. When a Workflows doc says "the orchestrator", assume it means
the Actions workflow until proven otherwise.

**Double-dispatch is prevented by a heartbeat, not by a lock — when the dispatch lane is on.**
With `ORCH_DISPATCH_LANE=1`, `orchestrate.sh --active` writes a freshness heartbeat to the handoff
dir and the lanes' prerun reads it and halts that round ("legacy cron yields this tick"). With the
default `ORCH_DISPATCH_LANE=0` there is no heartbeat and the tick does not delegate remotely.
Fail-open: absent, stale or malformed → the lanes proceed as normal. So at any moment one side
drives, not both — but the exclusion is COARSE (whole round, ~15-minute freshness), not per-target.
Do not add a second dispatch path assuming per-issue locking.

### The rule

**Before making or acting on ANY claim about the fleet — how much work exists, why nothing is
happening, what the fleet is doing, whether a lane fired — read the owning `Workflows` doc and NAME
IT.** A local JSON artifact, a `backlog.json`, a readiness count or a capability inventory is
downstream of that pipeline and does not answer the question. The documented failure is exactly this:
an agent read an empty approved-issue queue and concluded "the opener has nothing to do", which was
wrong because the selection space also includes already-published issues.

**Metrics from this tree are SCOPED TO THIS TREE.** `backlog.json` item counts, `issue_readiness`
verdicts and `true_open` measure *this tool's own dispatch lane*. They are not fleet throughput.
Report them with that scope attached or the next reader will repeat the error.

## 0. Dedup-before-develop (MANDATORY — this project's #1 failure mode)

The Orchestrator's dominant defect class is **built-and-forgotten features**, not bugs. Six
fully-built subsystems were found dormant and (re)activated between 2026-07-03 and 2026-07-08 —
each had working code and selftests, but nothing invoked it, or an unexported `ORCH_*` flag held it
back. Adding a "new" feature that already exists is the easy mistake here.

**Before writing ANY new feature, run this check and record the result in your plan:**
1. Grep the tree for the capability by concept, not just name (e.g. searching "thompson", "resume",
   "calibrat", "adversar", "drain" before building routing/recovery/calibration/review/quota work).
2. Read the historical dormancy inventory:
   `Code/Audits/Orchestrator/2026-07-08-dormancy-rescan.md` (available only on the owner's machine,
   not in a fresh clone), then generate current activation truth
   with `python3 src/capabilities.py inventory`. Feature maturity is not activation evidence.
3. Search the improvement log — `python3 src/improvement_log.py search <term>`. Items carry status
   notes and many "ideas" are already DONE. The log is machine-local evidence living outside the
   tree, so **use the accessor, never a path**: it resolves `$ORCH_LOCAL_RUNTIME` for you, prints
   each hit under the item that owns it, and — when the log is not on this machine — names what is
   missing and exits 2 instead of looking like "no matches". `IMPROVEMENT_BACKLOG.md` in the tree is
   a pointer, not the log.
   Adding a file under `src/`? Its docstring needs a `Nearest: <module>.py - <how it differs>` line, or
   the pull request's "New module check" fails (`python3 src/feature_scan.py --nearest <file>` lists them).
4. If the capability EXISTS: the task is to **wire/activate/extend or un-gate it** (and say so),
   not rebuild it. If it exists but is deliberately gated, treat flipping the gate as the change and
   justify it. Only build new if the concept genuinely isn't present.

State the dedup finding explicitly before implementing. "Checked X/Y/Z; not present; building new"
or "exists at file:line, dormant behind FLAG; activating." **Record it in the capability's ledger
`notes`, not just in the plan** — plans are not durable, which is why this rule was re-broken twice
after it was written.

**`ADDING_CAPABILITIES.md` is the procedure, and it is ENFORCED.** Run
`python3 src/capability_admission.py --preflight '<spec json>'` before writing code: a capability must
arrive with a dedup finding, a caller, a heartbeat, a recurrence fixture, an outcome path, a kill
switch, a rollback, an expiry-or-cadence, **a surface that can offer it, and a consumer that
is shown to act**.
`test_capability_admission.py` fails the suite otherwise, and also fails on a citation to a dated
record that does not exist or a deadline that passed with no record. That doc lists the failure modes
behind those ten requirements; read it before adding or reviving a capability.

The ninth is the newest and the one `--preflight` exists for: findability is **declarable**, so a
capability no surface will ever offer is a design answer you get before writing code rather than a
second project afterwards. Each requirement carries its own enforcement date
(`capability_admission.REQUIREMENT_ENFORCED_FROM`), because a rule added later is red on arrival for
everything that predates it, and a gate red on arrival gets switched off.

For model/profile or compiler work, also inspect `execution_profiles.py`,
`completion_event_adapter.py`, `pattern_miner.py`, `capability_compiler.py`, `evidence_schema.py`,
`consumer_sync_shadow.py`, `runner_effect_bridge.py`, `cadence_registry.py`, `repo_knowledge.py`,
and `synthesis_promotion.py`; these are the canonical
extension points. Synthesis promotion may add only subordinate delivery phases mapped back to
`capabilities.CANONICAL_STATES`; it must not create a second lifecycle enum or delivery controller.
Do not create a second event log, model registry, or capability inventory.

## 1. Editing & sync

- **Git is canonical** (`stranske/Orchestrator`, public) as of 2026-08-21. The Dropbox tree is a
  working clone, not the source of truth — commit and push; do not leave work only on disk.
- **Three trees, and they are not interchangeable.** (1) the repo/clone you edit; (2)
  `~/.codex/orchestrator-mirror` (available only on the owner's machine), which launchd actually RUNS
  — run `orch-sync-mirror.sh` (available only on the owner's machine) after
  every edit and confirm with `cmp`, because unsynced edits do nothing; (3) `$ORCH_STATE_DIR`
  (default `~/.codex/orchestrator`, available only on the owner's machine), the machine-local state,
  which is never committed.
  `cmp`-clean is not agreement: take the verdict in the MIRROR'S SHAPE, since a path resolved
  relative to a module's own directory is right in one tree and wrong in the other. That verdict is
  CI's `exec-mirror` job, on every PR and on main. Since 2026-11-08 a sync deploys only a commit
  with a green CI run, after a seconds-long check that the flat copy loads, and rolls back if the
  live path does not (see "which verify runs are needed" below).
- **The modules live in `src/`, the tests in `tests/`, and the CHECKOUT ROOT IS NOT THE MODULE
  DIRECTORY.** Those were the same directory until 2026-08-23, and every path in the tree was
  derived from that accident. Two questions with two answers now: sibling modules resolve from
  `paths.MODULE_DIR`, while `orchestrate.sh`, `.verify-floor.json`, `pyproject.toml` and the docs
  resolve from `paths.REPO_ROOT`. **Never write `Path(__file__).resolve().parent` for a repo-root
  file, and never hardcode `parent.parent` for it either** — `paths.checkout_root(module_dir)`
  applies the rule, and the rule is DETECTED (module dir named `src` ⇒ checkout is its parent, else
  they coincide) because THE MIRROR IS FLAT. A hardcoded prefix is right in one tree and wrong in
  the other, which is the failure `capability_activation_audit._fleet_roots` already documents.
  `orchestrate.sh` does the same detection in shell for `$ORCH`. Verify with
  `python3 src/verify.py`.
- **A remote merge is inert until the mirror is synced.** Keep that gap manual. It is the only
  circuit breaker between an agent's change and the dispatcher that dispatches those agents.
  **The `src/` move needs a one-time patch to `orch-sync-mirror.sh`, which lives outside the repo
  (available only on the owner's machine):
  its `cp "$SRC"/*.py` now matches nothing.** The patch and how to confirm it are in
  `docs/MIRROR_SYNC_PATCH.md`. Until it is applied the mirror has no modules.
- Run the touched module's `--selftest` (the project's test suite). Add a selftest case for new
  behavior, including a deliberate-break→revert demonstration for correctness-critical logic.
- **A WIRING PIN NAMES THE FRAGMENT, NEVER THE STATEMENT.** Several checks here assert that a
  helper is actually CALLED by searching the module's own source, because this repo's founding
  defect is code that exists and is never invoked. That technique is right and it stays — but three
  of those pins fired on 2026-08-23/24 against changes that were entirely correct, because each
  pinned a whole line: the pin file's baseline citation, `test_verify_coverage_mode`'s
  `verify(...)` call, and `verify.py`'s own `--update-floor` guard. Reformatting a call across
  lines, or adding an argument, is not a regression; a test that says it is gets waived, and a
  waived test protects nothing.
  **Pin the smallest fragment that would be ABSENT if the wiring were removed.** No newlines, no
  indentation, no trailing `:`, no full argument list — nothing a formatter owns. Keep splitting
  the literal (`"and not " + "_blocks_floor_update(problems)"`) so the needle cannot match its own
  line, and put the reason beside it. Where it is cheap, assert the BEHAVIOUR instead and delete
  the pin: `test_coverage_never_changes_the_exit_code` now asserts "coverage is not among the
  kwargs" rather than "the call reads exactly thus", which is strictly stronger — it catches a
  coverage input in any formatting.
  **AND THE PIN MUST ASSERT ITS NEEDLE MATCHES EXACTLY ONE SITE — `count(...) == 1`, never `in`.**
  Everything above is about the false POSITIVE, a pin firing on a correct change. The opposite
  mode is worse and was undocumented until 2026-08-29: a pin that silently STOPS FIRING. A pin
  proves the wiring only while its needle is unique; the day a second call site appears, deleting
  the site the pin MEANS leaves it matching the other one, and the guard passes over the restored
  defect. That is not hypothetical — `verify.py`'s exec-mirror pin failed to fire against a
  deliberate break for exactly this reason, because the detected shape was reaching the ceiling
  check and the summary renderer through two separate calls. The break demo is what caught it; an
  `in` pin would never have. Uniqueness DECAYS QUIETLY, so assert it. All six pins in this repo
  were audited that day and every needle matched exactly once, so the assertion pins a property
  that already holds and makes its loss loud.
  Two corollaries worth stating. A count above 1 is usually a design smell, not a pin problem:
  when two consumers reach the same decision separately they can disagree, so route them through
  one call (`_ceiling_report` returns the ceiling verdict AND its rendering from one shape
  decision) and the pin becomes unique again for free. And prefer a REGISTRATION-FREE design over
  a pin wherever one exists: `--update-floor` used to write a whitelist of the floor keys it
  recognised, so every new key needed remembering and forgetting was silent; it now names the
  three keys it re-measures and carries everything else through, which removes the failure instead
  of pinning it.
- Register or update lifecycle state in `capabilities.py` for any new/wired capability. Run
  `python3 src/capabilities.py --selftest` and `python3 src/capabilities.py --json validate`. Never mark a
  capability active from code existence, a passing selftest, or a feature-registry maturity alone;
  activation requires executable producer, consumer, outcome, expiry, kill-switch, and rollback
  evidence.
- **Verify with `python3 src/verify.py`, never with `for t in test_*.py; do python3 "$t"; done`.**
  Most test files are pytest-only: run directly they define their tests, execute nothing, and exit
  0 — which is how 9 failures and a two-month-old broken selftest went unnoticed. `verify.py` runs
  real pytest, reads the COUNTS rather than the exit status, enforces a collection floor so tests
  silently ceasing to run cannot look like tests passing, treats a silent zero-exit selftest as a
  failure, and runs the five capability gates. CI runs the same command on a clean machine.
- **Which verify runs are needed (the owner's decision, 2026-10-02).** `verify.py` checks the WHOLE
  tree it runs in, never one session's work. So on any one tree only the latest run counts, and a
  session's full run re-checks all of main to cover its own small change.
  - **A session's PR verdict is CI's `verify.py` on the PR head.** CI runs the same suite on a clean
    machine in about two minutes and cancels runs a newer push supersedes. Locally, run the tests
    and `--selftest`s of the modules you touched.
  - **Run the full local `verify.py` only for what CI cannot check.** That means a change to the
    capability ledger, lifecycle, admission or binding code, or to anything CI's verify summary
    lists under `SKIPPED`. CI's ledger is bootstrapped (16 rows against the ~48 live ones), and its
    run skips 26 tests, 7 selftest sections and parts of two gates, so a red there is invisible to
    it.
  - **A sync deploys what CI verified (owner, 2026-11-08); the full suite does NOT run again here.**
    `~/.codex/bin/orch-mirror-sync.sh` (and the other `~/.codex/bin/` and `~/.codex/orchestrator/`
    sync files below are available only on the owner's machine, not in a fresh clone) requires a
    green `ci.yml` run on the exact commit it ships (main's
    HEAD, or while HEAD's CI is pending or red, the newest green first-parent commit newer than the
    deployed one: `docs/MIRROR_SYNC_PATCH.md`, "A busy main deploys its latest green commit"),
    builds the flat copy with the copy script, checks that it LOADS (`~/.codex/bin/orch-mirror-smoke.py`:
    every module imports from the mirror directory and `orchestrate.sh` parses, relative to the
    incumbent, about 10 s), installs it as a new generation, re-checks the live path, and swaps the
    link back to the previous generation if that fails. Tests that read live machine state run
    afterwards in the background, FYI only (`~/.codex/orchestrator/mirror-drift/`). Every attempt is
    one line in `~/.codex/orchestrator/mirror-sync-history.jsonl`. Why: on 2026-11-08 the
    whole-suite local run took 21-78 minutes and four attempts deployed nothing, failing on a
    clock-dependent test, on local contention flakes, and on a test reading a live file another
    agent had just edited; none of the failures came from the code being shipped. Do not put new
    checks into the deploy path: a check on live state belongs in the drift report, and a check
    on the code belongs in CI. `docs/MIRROR_SYNC_PATCH.md`, "The verdict is CI's".
  - **The whole-suite local run is `orch-mirror-sync.sh --full-local-verify`**, needed for an
    unmerged or uncommitted tree and worth taking for a change to the ledger, lifecycle, admission
    or binding code (see "Run the full local `verify.py` only for what CI cannot check" above). It is the pre-2026-11-08 default,
    described next. `scripts/verify_before_sync.sh SRC` builds a throwaway mirror from the sync's own
    source with the real copy script, isolated as `docs/MIRROR_SYNC_PATCH.md` prescribes. It
    verifies that mirror on a scratch COPY of the live state, because `verify.py`'s `ledger
    validate` gate is a writing load and must not write the live ledger before the copy. Before
    `verify.py`, the tree's own first-tick ledger load runs on that copy (`capabilities.py
    seed-declared`), so every row the tree declares is judged registered, as it will be live:
    a newly declared capability cannot block the sync that deploys it (2026-10-06). It then
    re-checks both the source identity and deployment-payload digest, then publishes that payload
    only on green. The sync wrapper `~/.codex/bin/orch-mirror-sync.sh` installs the verified snapshot;
    it never re-reads the source or refetches the registry. A red or missing helper stops before
    deployment with the one explicit `--no-verify` command (that doc's patch, applied 2026-10-02).
  - Measured when this was decided: a contended local run took 25 minutes for 7 minutes of CPU,
    and about half the time of its slowest checks was spent blocked on the machine-wide ledger
    lock. CI ran the same suite in 1m40s.
- **The collection floor is an EQUALITY on main; on a pull request it may LAG.** `collected` in
  `.verify-floor.json` must EQUAL what pytest collects on main: too few fails (tests stopped
  running), and since 2026-08-23 too many fails as well. A floor BEHIND reality is permissive by
  exactly the gap, and that direction was silent for as long as it existed — four drifts (21 low at
  the worst, then 8, then 1, then 2) each caught only because somebody happened to look. Main's
  equality is enforced by the push-to-main run and healed by the `reconcile-floor` job
  (`verify.py --aggregate <shard-evidence dir> --reconcile-floor`, the `chore(floor)` commits). That job reads the
  SAME shard evidence the gate reads, never a separate whole-suite run: on 2026-12-09/10 a test that
  failed only in whole-suite shape refused the write and held main red for 31.6 h with every shard
  green. The whole-suite shape runs in `whole-suite.yml`, its own red naming the test, which holds
  neither the floor nor the deploy. Main's ci.yml runs never cancel each other. Since 2026-12-11
  a push to main is green once its own reconcile job has written the drift (that job is red if it
  cannot). When a ci.yml run on main ends red while its commit is still main's head with no green
  run, it is re-verified once by `scripts/ci_reverify.sh`, triggered by that run's red, never by a clock: `ci-reverify.yml` runs it when a push run completes, and ci.yml's last job runs it inside a dispatched run (GitHub raises no `workflow_run` for those). On a PULL REQUEST, CI runs
  `verify.py --floor-may-lag`: a floor behind the tests you added is reported and forgiven, and a
  collection DROP still fails, because the right number is only knowable on the merge result and main
  moves under the branch (one one-line change needed six re-measurements in two hours). So **a PR
  that adds tests may leave `.verify-floor.json` alone**, and the autopilot's lane rounds do: two
  PRs that both edit these two lines conflict in git every time main moves it (2026-10-18: two lane
  PRs stayed unmerged for 17 and 27 hours while main moved the floor every 15 to 60 minutes, and 6 of
  the 15 test-adding commits before them had merged without touching it). If you DO edit it, CI
  prints the two integers to write, and **REBASE before re-measuring** — the number is a property of
  the merge result, not of your branch. `passed` stays a MINIMUM on `passed + skipped`, because only
  collection is machine-invariant — a skipped test is still a collected one, so a bare runner and
  the owner's machine collect the same number while their pass/skip split differs. `--update-floor`
  is not blocked by drift (that would be a gate forbidding its own drain) and now APPENDS to the note
  rather than replacing it.
- **A new test module needs NO entry in `config/test-shards.json` (2026-12-14).** The file holds PINS
  (balanced placements from `tools/make_test_shards.py`); `src/shard_plan.py` places every other
  module under `tests/` by a stable hash of its path, for the shard runner, the aggregate, the PR
  Gate's matrix and the runtime-AC head check alike. Two PRs that each add a test file therefore no
  longer conflict on that list (#1793 and #1805 did, as did #1796 and #1805 on a missing entry). Do
  not append new files to the list. A module pytest collects that discovery does not reach still
  fails loudly (`test_shard_lists_partition_every_collected_test_exactly_once`, and the floor
  equality); `python3 src/shard_plan.py --summary` prints how many modules are unpinned.
- **A check whose PREREQUISITE is absent skips with the missing thing NAMED, and skipping is
  bounded.** Some checks need what only a running instance has (available only on the owner's
  machine): the populated capability ledger,
  an installed agent CLI, `~/.codex/skills`, the version-capable Codex binary. Those gates live in
  `env_prereq.py` — detect the prerequisite, never `$CI`, so the same code is right on any machine.
  Three rules, and they are enforced, not advisory: every skip carries a reason naming what is
  missing; `verify.py` prints all of them so a green run always states what it did not check; and
  `.verify-floor.json` caps the number of skipped tests, selftests and gates, so skipping one more
  thing than agreed is a RED, not a footnote. Raising a ceiling means agreeing that one more thing
  goes unchecked — do it deliberately and say why. When a check fails only because a stub leaked
  (a monkeypatched `Popen` catching a model-catalog probe, say), the fix is isolation, not a skip:
  that makes CI run MORE. **Never turn a real failure into a skip**, and never add a skip without
  a reason string — a reason-less skip is indistinguishable from a pass, which is this repo's
  founding defect wearing a different hat.
- **A CEILING BOUNDS ONE DEPRIVED SHAPE, AND THERE ARE THREE.** `skipped_max` was measured on a bare
  GitHub runner — no agent CLIs, no `~/.codex/skills`, no app bundle, no populated ledger — and was
  then also applied to the EXEC MIRROR, which is the opposite deprivation: every local prerequisite
  present, but a flat file copy with no `.github/` and no `.git`, so it skips 31 tests a runner
  skips none of. One number over two populations is the latched-gate defect in its purest form, and
  the symptom was total: `python3 verify.py` from `~/.codex/orchestrator-mirror` was RED on every
  input including a correct tree, for as long as it existed — while §1 above makes that run the
  verdict. Raising the number would have been the wrong repair; it would have handed the RUNNER
  five units of slack, where 26 is the measured bound. **Each shape carries its own agreed number,
  measured where it is enforced**: `env_prereq.exec_mirror_shape()` detects the tree (both marks
  required, `$CI` never consulted) and `verify.shape_key` derives the floor key, so any ceiling may
  carry a shape variant and an unset one falls back to the base. The summary always prints which
  tree it decided it was in. **The third shape (2026-10-04) is CI's flat copy**: the `exec-mirror`
  job verifies the tree a sync ships, built by `scripts/build_exec_mirror.sh` (the one copy
  contract, which the owner's copier calls), and on a runner that tree is deprived BOTH ways, so it
  skips the git family AND the runner family. `env_prereq.bare_machine()` tells that machine from
  the owner's (every local prerequisite absent; any one present, or unreadable, means
  provisioned), and `verify.tree_shape()` applies `bare_mirror_*`, measured in that job. A
  file a test or the tick reads at run time ships from that builder, in the change that starts
  reading it; the job fails the PR otherwise. When you add a ceiling, ask which shape you
  measured it in before writing the number down. Since 2026-10-02 the sync also ships `.github/`,
  `docs/`, `.gitignore` and `ruff.toml`, so the mirror's one remaining absence is `.git` (21 skips),
  and its marks are *flat* and *not a repository*. A mark that stops being true of a tree mislabels
  it silently, so whenever the sync starts shipping something, check what `exec_mirror_shape()`
  keys on.
- **State lives behind TWO variables and they are not the same.** `ORCH_STATE_DIR` holds the audit
  cache, firing-monitor and redirect-sweep state; `ORCH_LOCAL_RUNTIME` holds the capability LEDGER
  and the Brain. Pointing only the first at an empty directory and concluding "the suite is
  state-independent" is exactly the mistake that made the first CI run red — the ledger never
  moved. Set both when testing a fresh-machine claim.
- **`verify.py` judges a PRIVATE COPY of the ledger and the Brain** (2026-10-02). It copies both
  when the run starts and points every child at the copy through `ORCH_CAPABILITIES_PATH` and
  `ORCH_FEEDBACK_DB`, so no read queues behind the tick's lock and a branch's declarations and
  migrations cannot reach production. The copy is of the live files at the START, so a row another
  session registered earlier is still seen, and the next bullet still applies. A copy that FAILS
  stops the run before any child starts; it never falls back to the live files. **A sandbox that
  moves `ORCH_LOCAL_RUNTIME` must also drop those two variables**, because an explicit path wins
  over that default and an inherited one leads back out of the sandbox
  (`rail_exercise.sandbox_overrides()`). `ORCH_VERIFY_LIVE_STATE=1` runs against the live files.
- **The LEDGER is shared per MACHINE; CODE is branch-isolated per WORKTREE — so a row can outrun
  its module.** A capability registered by another session sits in `$ORCH_LOCAL_RUNTIME` for every
  worktree, while its module exists only on that session's branch. `verify.py` then goes red HERE
  with three checks naming only the missing admission parts (`caller_exists`, `heartbeat`,
  `fixture`), which reads as "registered with no implementation — retire it". Retiring the row or
  waiving it DISCARDS finished work, and CI cannot catch the confusion because `ci.yml` bootstraps
  an empty ledger. **Never retire or waive a row before checking whether its module is simply
  elsewhere.** The three checks and the `verify.py` summary now say so themselves, from
  `capability_activation_audit.entrypoint_presence` / `absent_entrypoint_note`, which name the
  sibling checkout the code was found in — but read the message rather than the missing-parts list.
  **And FETCH BEFORE you conclude the code is nowhere.** An empty
  `git log --all --oneline -- <file>` proves nothing until the refs exist locally: `--all` searches
  the refs this checkout HAS, so an unfetched sibling branch reads as "no such file was ever
  committed anywhere". That false negative is what produced the wrong verdict on 2026-08-22 and cost
  a full session. `git fetch origin` first, then search. The honest verdict on a branch carrying
  someone else's ledger row comes from a fresh-state run with BOTH `ORCH_STATE_DIR` and
  `ORCH_LOCAL_RUNTIME` pointed at empty directories, which is what CI does.
  The reverse case is not history either: a row THIS tree declares (`capabilities.declared_row_ids`:
  every `KNOWN_GATES` entry, and every `KNOWN_DECLARATIONS` entry that declares a status) is
  registered by the deployed copy's first writing load, at its declared status and never `active`.
  A checkout sees its own declarations in memory and never stores them in the live ledger
  (`capabilities.declaration_write_refusal`), so an unmerged branch's declarations cannot add, change
  or retire a live row. A load still retires a stored row that has reached its own expiry. A
  declared row's absence only means the deployed copy has not run it yet, and
  `env_prereq.ledger_rows_absent` says so in the skip reason. Registering it by hand or raising a ceiling for it is never the fix.
- **The split is TOOL vs EVIDENCE.** Generic capabilities, gates and tests are committed. This
  instance's evidence is not (available only on the owner's machine, not in a fresh clone):
  `CAPABILITY_USEFULNESS.md`, `LOCAL_POLICY.md`, `*.local.md`,
  `experiments/`, `ux_reviews/`, `data/`, `Audits/` — gitignored in the tree — plus the ledger, the
  Brain and the **improvement log**, which live outside it under `$ORCH_LOCAL_RUNTIME`. When adding a
  personal figure — spend, availability, a habit — it goes in `LOCAL_POLICY.md` (owner's machine
  only); the code refers to it. The boundary is file location, not recall. Published VENDOR list prices are fine and are kept
  deliberately: they are public and they are the model-tier rationale.
  **Evidence an agent is REQUIRED to read must go outside the tree behind an accessor, not
  gitignored inside it** — a gitignored path is absent from every worktree, which is how §0 step 3
  became unfollowable. `improvement_log.py` is the pattern: a tracked pointer of the same name, an
  accessor that resolves the path, and a named absence when the file is not on this machine.
- A live fleet tick runs hourly and writes only to worktrees/state, never to this canonical tree —
  but if another interactive/headless session is editing here too, coordinate (the fleet-checkout
  hazard is real; see the user's memory). Look before overwriting a file you didn't create.

## 2. Learning-loop integrity (don't corrupt the Brain)

- Route weights learn from `outcomes`; keep the un-gameable label (durability, verified success),
  never green-CI-alone. Infra/killed failures must be classified `transient_infra` (excluded from
  learning) — don't let environment noise train as agent incapability. That includes a run the
  provider refused before any work, which only an event stream can show (codex's `turn.failed`;
  `ledger_reconcile.provider_limit_before_work`): a text-only log is unknown, never a guess. A
  delegate whose target issue closed through a PR none of its candidate branches produced is
  `unattributed_closing_pr`: never FAIL (someone delivered, possibly this run on a branch it chose) and never PASS (nothing
  shows it was this run). A remote DELEGATION (the tick labelled a target `agent:<X>`) is credited,
  PASS or FAIL, only with its own PR — the labelled PR, or the PR on `{agent}/issue-N`, never another
  agent's or lane's branch — when that PR settled after the label and keepalive's runner records
  show a completed round of the labelled agent on it since then; otherwise it is
  `unattributed_delegation` (none of the 9 merged delegation PASS rows met that bar). So is a
  delegation whose issue closed with no PR of its own and no closing PR: the labelled agent never
  had a PR to run on (owner decision 2026-10-04; a LOCAL run keeps that case's FAIL). A merge the
  durability sweep cannot judge closes as `unjudgeable`: `unjudgeable_merge` when it is not the
  run's own, `broke_later_unchecked` when no fix-PR read reached it, `broke_later_unstated` when a
  later fix PR names it without stating that it repairs it. `broke_later` needs a STATED repair (a
  sentence naming the merge that says this PR repairs, follows up, reverts or corrects it;
  `durability_sweep.reference_relation`), never a bare `#N`: 87 of 129 naming pairs behind the 134
  bare-reference rows on 2026-10-12 were siblings, rebase bases or link lists. A repair that never names
  the merge counts too when it is a later fix PR that closes the SAME issue within 30 days and changes
  lines the merge wrote (`durability_sweep.SAME_ISSUE_REPAIR_WINDOW_S`, 2026-12-12: #478 repaired #457
  through issue #417 without naming it), was OPENED after the merge (one opened before is a parallel
  attempt) and is on an issue at most `SAME_ISSUE_MAX_CLOSING_PRS` PRs close (an epic's PRs are its
  steps: 3 of the first 5 live relabels were these, 2026-12-13); a read that cannot run is unknown. Rows judged
  `durable` before that rule are re-read under it once (`SAME_ISSUE_BACKFILL_PER_RUN` a sweep, newest
  first; the summary line prints what remains). A row GitHub does not answer
  about waits at most `durability_sweep.RETRY_HORIZON_DAYS` from its first unanswered run, on one
  clock: then an unanswered lookup or revert check closes as `unjudgeable_merge`, an unread fix
  window as `broke_later_unchecked`. An unread window is never `durable`, because a durable label
  trains as a success. Every learner excludes all these classes through ONE set,
  `feedback.LEARNING_EXCLUDED_FAILURE_CLASSES`, and a role run inherits the class with the verdict.
  A LOCAL run's candidates start with the branches it pushed from its own worktree, read from git's
  reflogs when it completes (`pushed_branches.py`, Brain table `run_pushes`), never from the
  transcript. A PR there counts only if the run opened it inside its window, and a run without a
  usable record resolves exactly as before: unknown is not false.
  A LOCAL run's own PR closed unmerged is credited with the merge of the ONE PR linked to its issue
  whose commit list holds the closed PR's head commit, merged after the run started, when the run
  opened that PR (created at or after its start): the lanes rehome a PR at the same head
  (`outcomes.judge_replacement`). Never by branch name (#411 measured that), and never a replacement
  with different commits: that is different work, and the FAIL stands. An answer that cannot single
  one out, or a closed PR older than the run, is `unattributed_replacement`, excluded like the rest.
  A KEEPALIVE run IS its PR, so the same read decides its closed PR differently: the carrier is
  recorded as its own keepalive run with its own verdict, and crediting the closed PR too would count
  one delivery twice. A PR linked to its issue that carries its head (merged after it opened, merged
  before it opened, or open) ends the run with no verdict, `carried_by_other_pr`
  (`outcomes.judge_keepalive_replacement`); an answer that cannot single one out is
  `unattributed_replacement`, as for a local run; no carrier, or no linked issue, keeps the FAIL.
  An issue was closed through a PR only if that PR MERGED by the time the issue closed
  (`outcomes.CLOSING_PR_MERGE_SLACK_SECONDS`). GitHub also lists every PR that links the issue
  later, which cannot have closed it: those are named in the notes and never counted, and a
  reference whose merge time cannot be read leaves the run unanswered, retried at the next ingest.
- Missing cost/effort telemetry must never read as "free" — impute it (see feedback.relearn_quality).
  And a PARTIAL or sparse number is UNMEASURED, not cheap: cost enters the learners on one scale only
  (`feedback.COST_SCALE`, from `COMPLETE_COST_SOURCES` at `MIN_COST_COVERAGE` coverage); a LangSmith
  trace prices one call and a ledger row carries latency only, and v61–v65 ranked cursor first for
  implementation on 76 such rows. Both learners consume those three names; do not add a fourth scale.
- New evidence sources go through feedback.py's tables + a migration; don't fork a parallel store.
- Execution provenance is causal: only a successful `operation_role=worker` attempt with an explicit
  provider-resolved model can support exact-model claims. Evaluator/verifier/replay traces and
  synthetic adapter tags such as `codex:full:default` must remain non-worker or unresolved.
- Model-profile trial transport is quarantine-only. Use `model_profile_trial_bridge.py` to validate
  the immutable packet/profile/registry/capacity contract, create deterministic request envelopes,
  and collect authenticated Workflows run/artifact provenance.
  Never copy `--model` into `reported_model`, treat a generic trace model as provider resolution, or
  send the trial through a workspace-write commit/push runner. A local Codex session rollout may
  establish CLI-reported identity, but subscription execution has no independent provider-resolved
  immutable identity; keep that field null and quarantine before learning/promotion. **A CLI-reported
  identity is enough for PLACEMENT ADVICE (owner decision, 2026-12-20)**: the trial's summary records
  it as `identity_basis: cli_reported`, and its renewal condition accepts it. It never makes a result
  learnable or promotable on its own. The dedicated pinned read-only Workflows runner is the only
  allowed remote trial path; normal Keepalive must reject trial profiles. The quarantine ingestion
  write is one transaction (`feedback.ingest_profile_trial`, `BEGIN IMMEDIATE`, rolled back on error).
- Experiment artifacts and evaluations use arm + member + profile identity. Never collapse two
  same-agent arms back to the provider name, and never use the averaged legacy projection when an
  exact member identity exists.
- Research acquisition yields to production/range reservations and must pass the durable subject
  fingerprint/cooldown/backlog gates. Repeated research on one subject must retain its subject
  weight in `relearn_quality`; do not treat correlated arms as independent evidence.
- Completion observations are seven-phase, canonical, and append-only. A compiler may emit only
  candidate IR with provenance, counterexamples, TTL, and a rollback/tombstone path. It must not
  dispatch, activate, or infer a capability from raw prompts or synthetic artifacts.

## 3. Human involvement (hard constraint)

The owner's weekly attention budget is small and shared across every system; the figure is in `LOCAL_POLICY.md` (available only on the owner's machine, not committed). **Never add an approval,
review, label, or check-in step that can accumulate a backlog.** Any human touchpoint must be
non-blocking with an auto-expiring default (see the owner-question protocol: agents proceed on a
default; unanswered questions ratify at expiry). There is NO human code-quality review gate in this deployment — use
machine ground truth / consensus / referees for judgment, never an owner code-review gate. No
publishing suggestions. Before proposing any recurring human step, do the attention-cost math (the
global `~/.claude/human-involvement-check` skill, available only on the owner's machine).

## 4. Safety switches

Default-OFF `ORCH_*` flags are deliberate (`ORCH_RESEARCH_ARM` for opt-in research launches, and
since 2026-09-03 `ORCH_DISPATCH_LANE` for the tick's own remote dispatch lane and heartbeat). See
`orchestrate.sh` as the source of truth for all other switch defaults and retired flags.

**Moratorium on new instruments — LIFTED 2026-09-21 by the owner.** The 2026-09-03 assessment's
item 8 held every new capability, ledger, measurement surface and instrument until one of its items
changed a measured fleet outcome. That condition was met on 2026-09-04: the fleet-gates sweep (#203)
flagged the Maint 68 promote latch, the repair landed in Workflows #3337, and promote ran after 8.5
days. The bar for anything new is now the admission gate alone — `ADDING_CAPABILITIES.md` and §0's
dedup-before-develop: a capability arrives with its ten parts and a stated task it will be scored
on, or it does not arrive. The objective in §−2 still governs: build nothing whose only output is a
measurement of itself. Flipping a default-OFF flag is still a real change: justify it, prefer the
system's own evidence gate where one exists (e.g. exploration_review for routing mode), and update
the gated-features list in README.md + the dormancy inventory.

## 5. Keep the docs true

When you activate a dormant feature, un-gate a flag, or add a subsystem: update its lifecycle
record, regenerate the capability inventory, update README.md's functionality section if the
topology changed, and record a status note on the relevant improvement-log item with
`python3 src/improvement_log.py append <item-ref> "<note>"`. Use the accessor rather than editing a
file: the log is machine-local (outside the tree), the accessor finds the item and places the dated
note inside it, and it REFUSES on an ambiguous or unknown ref rather than guessing — a note filed
against the wrong item corrupts the record it exists to improve. Do not duplicate lifecycle verdicts
in prose; stale parallel inventories are how features get forgotten.

## 6. Concept-first evaluation (MANDATORY before any verdict on a capability — owner rule, 2026-10-04)

**A capability's record under the conditions it happened to run is evidence about its WIRING, not
about its CONCEPT.** On 2026-10-04 ten of the thirteen rows expiring that week were recommended for
expiry, "hold" or "hand use" from their invocation records. Measured against the situations they
exist for, those recommendations were wrong on the facts. `role-prompt` had been declined 23 times,
every one at a single-body moment, while 927 issues were filed in 90 days, 738 of them in 99
batches of three or more — the exact situation it exists for — and no batch site had ever offered
it. `live-keepalive-supervisor` was recommended "hold until role-redirect works" without anyone
tracing whether it WOULD work then; it would not (a null `switch_agent` becomes a refused
`<next-agent>` placeholder in 0 of 903 proposals, `collect`/`inspect` verdicts are not applyable,
escalated PRs read as running). The owner's judgment: a verdict from the situation a capability
happened to be tried in, delivered by the person whose wiring failed it, is not an evaluation — it
is the kind of work that would stop anyone's development.

Before recommending that ANY capability expire, retire, hold, or be kept "for hand use", write these
six down, in this order, with the numbers:

1. **The concept, in one sentence, and every situation it applies to** across the Orchestrator and
   the fleet — not only where it was tried. (role-prompt: every batch of prompts or issue bodies —
   the repo-review uploader, the audit filer, the research-program briefs, dispatch prompts.)
2. **Demand, measured from the situation population, never from invocations.** Count how often
   those situations occur from live data (GitHub, the Brain, the lanes' artifacts), independently
   of whether the capability ran. "No demand" is a measured zero in THAT population. An invocation
   count of zero is a wiring fact with two opposite causes — nothing offered it, or nothing needed
   it — and does not distinguish them (ADDING_CAPABILITIES rule 6).
3. **The mechanism and its first weakness.** How value would reach the outcome in those situations,
   and which step breaks first: the caller, the input, the consumer, or the measurement. Trace
   downstream too. A capability that waits on another must be shown to work once the other does;
   "hold" without that trace is passivity with a label on it.
4. **The smallest FULL test of the concept in a real situation**: what must be built, wired or
   switched on to run it, the success measure, the date it is checked, and the verdict each result
   produces. A trial that cannot produce a real verdict — a closed epic, a fixture, a dead issue, a
   backend pinned to the one that fails — is REDIRECTED to one that can, not scored.
5. **Then the recommendation.** "Hand use" is not one: nothing triggers it, so it is expiry with a
   delay. A recommendation to expire must carry 1–4 and say why the concept has no place in this
   system, not why the last attempt failed.
6. **When you are about to conclude a capability lacks potential, the first question is whether
   the evaluation was deficient.** The assessor's own failures — wrong population, pinned backend,
   dead trial, unwired surface, numbers reconstructed instead of measured — count against the
   assessment, never against the concept. Answer that question in writing before the verdict.

**Machine side.** The value-chain monitor reports `situation_count` and `invocation_count` as two
numbers and prints `demand unmeasured` for a capability that declares no situation query; it never
prints `no demand` from an invocation count. Every renewal and every decided retirement cites the
measurement it rests on, and the monitor's row is that measurement: the weekly switch review writes
its readable report to `$ORCH_STATE_DIR/switch-review.md` (the tick passes `--text-out`), so a
verdict cites the capability's line there (demand, invocations, acted on, outcome, success, first
break; `$ORCH_STATE_DIR/switch-review.md` is runtime state available only on the owner's machine),
or runs `python3 src/switch_review.py` for a fresh one when the file predates its evidence.
Until 2026-10-12 the tick wrote only the JSON, the monitor's declared consumer `format_report` never
ran, and its section reached no reader.

**Audit side.** `ADDING_CAPABILITIES.md` Part 3 keeps the register of assessment failures that have
recurred here (A1–A10); an audit or exercise verdict states, per capability, which of them it checked
for. The repo-audit and rail-exercise skills carry the same rule, so an audit cannot conclude without
it.
