# Adding a capability to the Orchestrator

Written 2026-08-21 after reviewing the project's own record: the 2026-07-03 and 2026-07-09 audits,
the 2026-07-08 close-out, the activation-snapshot history, the scheduled-task run log, and the
interactive sessions. This is not a style guide. Every rule below is a specific failure that
happened, cost real time, and — in most cases — happened **again after a documentation rule was
written to prevent it**.

The governing lesson is in that last clause. §0 of `CLAUDE.md` has said "dedup before develop" since
2026-07-08, and August still turned up `watch.py` with no caller, `features.py` with no caller, and
two capabilities with no heartbeat. **A rule that lives only in prose does not survive the next
session.** So the countermeasures here are tests. `test_capability_admission.py` fails the suite;
this document only explains why.

---

## Part 1 — Why these requirements exist

Each requirement below was derived from a real, recorded failure in this deployment: subsystems that
shipped complete and were never invoked; an audit that closed "all findings resolved" while a third
of the capability set could not fire at all; a bounded trial whose scheduled review ran, wrote
nothing, and let a flag revert by timeout for over a month; and a promotion gate that counted rows
in a table nothing wrote for it.

The dated evidence for all nine failure modes is deliberately **not** committed — it names this
instance's repositories, PRs, spend and working constraints. It lives in
`ADDING_CAPABILITIES.local.md` (see `LOCAL_POLICY.md`), and the item-by-item status history lives in
the machine-local improvement log, reached with `python3 src/improvement_log.py search <term>`.

The governing lesson survives the split, and it is the reason this file has a test file rather than
only prose: **a rule that lives only in a document does not survive the next session.** `CLAUDE.md`
carried a "dedup before develop" rule for six weeks and more dormancy appeared anyway. So the
countermeasures below are enforced by `test_capability_admission.py`; this document only explains
them.

## Part 2 — The approach: what a capability must bring with it

Enforced by `capability_admission.py` + `test_capability_admission.py`. Run **before** writing code:

```bash
python3 src/capability_admission.py --preflight '{"capability_id":"capability:my-thing", ...}'
```

Its dedup step also lists what already EXISTS (since 2026-12-10, owner decision "feed the dup
check"): every reusable structure `feature_scan.py` finds unlogged in the feature registry, and every
registry entry, whose name or module matches the spec's concept terms — the capability id, `name`,
the `entrypoint` module stems, and an optional `concept_terms` list (give it the words you would
grep for). Each lead reads `exists at file:line, unlogged in the feature registry`, under
`dedup_scan` and in the `dedup_recorded` detail. It is advisory (a name match is a lead; it never
changes `ready_to_build`), read-only (`--apply` stays held), and fail-open (a scan that cannot run
says so in one line). It matches module NAMES only, so a symbol inside an unrelated module, or a
tool outside this tree, is still §0's grep to find. Each CLI run is recorded, and
`python3 src/capability_admission.py --scan-hits` prints how many runs found something.

**A new module says how it differs (2026-12-23).** A pull request that adds a file under `src/` needs one line
in that module's docstring, `Nearest: <module>.py - <how this one differs>`, naming at least one of its five
closest modules by description. `python3 src/feature_scan.py --nearest src/<new>.py` lists them before you push;
without the line the "New module check" fails and lists them for you. Extending one of them is the better answer
when it already does the job.

`preflight` answers the six declarable requirements immediately — including findability, which is the
one most worth learning before the code exists — and returns the other three (caller, heartbeat,
fixture) as explicit **obligations** rather than silently skipping them, because silently skipping is
how they got skipped.

### Important capability goals (U-GOALS)

A new important capability adds a `FEATURES` entry in `src/feature_goals.py`, with
at least one owner-stated goal and a named measure function. When the query does
not exist, return `Measurement(None, ...)` and print `unmeasured — would need <query>`.
A missing source is never zero. This is an admission checklist item, not a new
blocking gate. Weekly switch review always prints the ledger; the daily
`feature-goals` cadence reports and reconciles one `goal-drift` issue per feature
after `GOAL_SILENCE_DAYS` of observed drift, closing it on measured recovery.
It never blocks, pauses or expires a capability. Disable with
`ORCH_DISABLE_STEPS=feature-goals`; rollback removes the cadence and report call.

### The ten parts

| # | Requirement | The failure it prevents |
|---|---|---|
| 1 | **Dedup finding recorded in the ledger** | FM4 — six dormant subsystems, then more after a prose rule. The finding goes somewhere durable, not in a plan. |
| 2 | **A caller exists** | The single defect behind every dormant subsystem. |
| 3 | **A heartbeat on the executed path** | `issue-readiness` and `switch-review` both shipped working with no heartbeat, so neither could accrue evidence of its own usefulness. |
| 4 | **A recurrence fixture** | FM6/FM7 — makes "would it fire?" answerable without guessing, and makes the set countable. |
| 5 | **An outcome path** (declared consumer **and** learning sink) | FM2 — `reference-sync-hygiene` had a producer, consumer, kill switch, rollback and 367 events, and its gate still read an empty table. Without this, *"let evidence accumulate"* is an instruction that can never be satisfied. |
| 6 | **A kill switch** | An undeclared switch cannot be found in an emergency. The declared switch is enforced, not just recorded: compiled invocation reads the row's own `kill_switch` (`ENV=value`) and refuses as `kill_switch` while that env var carries the declared value. |
| 7 | **A rollback path** | — |
| 8 | **An expiry or a cadence** | Nothing may sit unexamined forever; that is how dormancy survives two audits. Invocation enforces the effective deadline — the stricter of the ledger `expiry` and the artifact `expires_at` — read-only and without waiting for a sweep, refusing as `expired` (and as `rollback_pending` while a rollback is pending) with no invocation written and no consumption edge recorded. |
| 9 | **A surface that can OFFER it** (`findable`) | FM10 — 22 of 43 capabilities were bound to no surface at all, so nothing could offer them and no amount of running could produce evidence for them. All 43 had passed admission. The rule existed — as prose, in this file. |
| 10 | **A consumer that is shown to ACT** (`consumer_acts`) | The closing-loop failure of 2026-10-13: every chain broke after "usable". Part 5 accepted a declared consumer as prose; this part requires `file.py:symbol` that resolves in the tree and, for a capability agents select, the value-chain monitor's `acted_on > 0` within 14 days of the first invocation. Binds from 2026-10-14. |

**A caller and heartbeat outside this tree** (parts 2 and 3). The lanes start capabilities from the
controller under `~/.codex`, where no call-graph scan can see them. Declare `external_caller`
(`{"path": <absolute .py outside the tree>, "function": <top-level function>}`) and
`external_heartbeat_max_age_seconds`. The caller is then proved by that function existing, and the
heartbeat only by a recent `invocation` event in the row's own ledger history, written by the code
itself each round (`closer_core.record_heartbeat`). A last-invocation stamp or a round file does not
count. An entrypoint outside the tree is trusted as declared. An entrypoint inside it (`local-loop`)
must also be NAMED by the caller function, as a string literal in its body or in a module constant it
reads, so an unrelated external function cannot stand in for the in-tree call-graph audit.

Enforcement binds on capabilities registered from 2026-08-21, and **each requirement carries its own
date**: findability binds from 2026-08-23 and the acting consumer from 2026-10-14
(`capability_admission.REQUIREMENT_ENFORCED_FROM`). The
pre-gate capabilities are reported as **legacy debt on every run** and do not fail the suite — a gate
that is red on arrival gets switched off, and then it protects nothing. The same reasoning applies to
a requirement added later, which is why the date is per-requirement rather than one global cutoff.
Legacy and pre-cutoff rows still print exactly what they are missing; the exemption lives on the row,
never inside the predicates, so debt can never read as compliance.

### Requirement 10 in detail: the consumer must be shown to act

Part 5 asks for a declared consumer and a learning sink, and for two months a sentence satisfied it.
Measured on the value-chain monitor of 2026-10-13: role-redirect invoked 743 times, 736 usable, acted
on by nothing; role-triage 690 / 631 / 12 acted on, 0 outcomes; every program chain broke after
"usable", at the step the declaration promised. Dedup: the concept existed twice (the part-5 string
and the ledger's `consumer_probe` evidence) and neither gated a new capability, so this part adds no
field; it verifies the one part 5 requires.

- **Static.** `downstream_consumer` names the acting rail as `file.py:symbol` (or `file.sh:symbol`),
  and `capability_admission.consumer_resolution` finds that symbol defined in that file. Prose fails.
- **Dynamic.** For a capability agents select (anything not `exercise_bound`),
  `value_chain_monitor.acted_on_index` — the weekly row's own count, consumed, never re-derived —
  must be above zero within `CONSUMER_GRACE_SECONDS` (14 days) of the first `invocation` event.
  Before the first invocation, and while the grace runs, the row passes and says so; a Brain the
  machine cannot read prints `unmeasured`, never `0`. An `exercise_bound` rail leaves no Brain edge
  and is judged by the rail exercise, so only the static step applies to it.
  Acting is capability-level: an influence edge records the run that consumed the output, not
  the rail, so the declared symbol is verified statically and the acting per capability.
- **Printed.** `format_report` prints one CONSUMERS line with every class counted (acting, in
  grace, not invoked, exercise-bound, unmeasured, never acted, prose, missing, undeclared) and the
  DRAINABLE set, which is a declaration edit each; when nothing is prose, missing or never-acted it
  prints that every declared consumer resolves and has acted or is within grace.

### Requirement 9 in detail: which surface can OFFER it (or why none can)

The first eight parts make a capability *invocable and observable*. None of them makes it *findable*.
A capability nothing binds is offered from a 40-plus catalogue queried generically, which is the
measured 13.62% selection condition — built, admitted, and still not chosen.

**This was prose in this file until 2026-08-23, and the measurement is what a prose rule is worth
here: 37 of 43 capabilities had no usefulness evidence, and 22 of those were bound to no surface at
all.** It is now the ninth predicate in `capability_admission.REQUIREMENTS`, and
`test_capability_admission.py` fails on it.

So when adding or reviving one, name its surfaces in `capability_advisor.SURFACE_BINDINGS` — the
skills or automations for which it should be in the small declared set — with a one-line reason each.
Keep a bound set to 3–7 entries; past ~10 it reintroduces the problem the binding removes, and a
selftest enforces the ceiling. Run `--preflight` first: findability is **declarable**, so the answer
arrives before the code is written rather than after.

**Three sub-causes, because the fixes differ.** The predicate names which one applies:

| cause | what it means | the fix |
|---|---|---|
| `bound_nowhere` | no surface declares it | add one entry to a surface's 3–7, with its reason |
| `bound_to_unconsulted_surface` | every binding names a surface no caller ever consults | bind a surface listed in `capability_advisor.CONSULT_SITES`, or make that surface consult |
| *(invoked without attribution)* | a surface runs the entrypoint directly and the invocation is credited to nobody | **not checked** — see below |

`CONSULT_SITES` is the other half of a binding, and until 2026-08-23 nothing declared it: `ci` bound
two capabilities and no caller anywhere consults a `ci` surface, while `opener-lane` and `closer-lane`
bind ten between them and both lane prompts consult with **no `--surface` at all**, so the declared
set never reaches the caller it was written for. A declared consult site is a falsifiable claim about
a file — the selftest opens it. Absent on this machine means *unverified*, never refuted; present and
no longer naming its surface is DRIFT and fails.

**A surface has exactly three honest states, and the selftest enforces it**: a caller consults it
(`CONSULT_SITES`), it deliberately binds nothing (`NO_BINDING` with the reason), or it holds bindings
nothing can reach and that is *recorded* (`KNOWN_UNCONSULTED`, with the reason AND the fix). A fourth
state — bindings nothing can reach and nobody wrote down — is what `ci` was, and it is invisible until
a capability is stranded on it, so it now fails `capability_advisor._selftest_findability` naming the
SURFACE rather than only the capability. `KNOWN_UNCONSULTED` is a record, not a waiver: capabilities
bound only there still fail requirement 9. And a fixed entry may not linger — the same selftest fails
on a stale one, because a cached reason that outlives its evidence is this workspace's named defect.

**What requirement 9 deliberately does NOT check**, stated here because a gate that cannot say what
it skipped is the same defect as one that cannot say what would clear it: a surface that invokes the
entrypoint *directly* without surface attribution. The `orchestrate` skill already runs `capacity.py`
while `windowed-capacity-policy`'s heartbeat sits behind `ORCH_CAPABILITY_HEARTBEATS`, which only a
live tick sets — so it is used and entirely uncredited.
`capability_activation_audit.heartbeat_reachable` was checked first and answers a different question:
it reports that row `reachable` via `orchestrate.sh (CLI)`, because it asks whether *some* driver
reaches the heartbeat, not whether *this surface's* invocation is attributed to the surface. Deciding
that needs the surface's own prompt, which lives outside this repository. Likewise
`repo-audit:fix` is *named* by its skill and never *entered* by a run; only trial records can show
that, never a table of files.

Binding is prioritisation, not concealment: an unbound capability is still returned, ranked after the
bound ones. That is deliberate — a capability that could never be selected could never earn the
evidence that would bind it.

### Commitments: a dated promise must leave an artifact

`capability_admission.commitments()` fails on:

* a **citation** to a dated record that does not exist (caught `orchestrate.sh:95`);
* a **deadline** that has passed with no audit record naming its subject (caught both expired
  windows — and through the second one, the dead ingest step).

Bounded trials end by **decision**, not by timeout. If the decision is "hold", that is a decision —
write it down with the criterion that would change it.

### Standing rules that are not yet tests

1. **Ask "can it fire?", never "was it used?"** — `capability_activation_audit` for reachability,
   `capability_recurrence_check` for historical replay. Non-use is a symptom with two causes and
   only one of them is the capability's fault.
2. **Test the mechanism, not the bug.** When fixing a defect a test asserts, rewrite the test around
   a synthetic fixture so it survives the fix. Fixtures may never error: an exception reads exactly
   like a real miss.
3. **Break→revert every correctness-critical assertion.** Prove the test fails without the fix.
   Three real holes in this work were found that way, including a waiver expiry of `9999999999`
   satisfying a "waivers must expire" rule.
4. **Re-run verdicts from the mirror.** `cmp`-clean is not agreement.
5. **Report the whole denominator.** Print the full roster with the ledger count by construction, so
   a subset cannot masquerade as the set.
6. **Never propose retiring a capability whose non-use you have not explained.** Distinguish "no
   demand" from "could not fire" first; they look identical in the data and have opposite fixes.
7. **No human touchpoint that can accumulate.** Every gate here fails to an agent-performable fix.
   Nothing in this document queues anything for the owner.
8. **Measure demand from the situation population, never from invocations** (CLAUDE.md §6). A
   capability's record under the conditions it happened to run is evidence about its wiring, not
   its concept; "never invoked" and "never needed" look identical in the ledger and are opposite
   findings.
9. **A trial that cannot produce a real verdict is redirected, not scored.** Scoring a dead trial
   (an epic closed before the trial ran, a fixture standing in for a live lane) records an opinion
   about the wrong thing, and that record then outlives its evidence.

### Part 3 — Evaluating potential: concept first (owner rule, 2026-10-04)

The ten parts say whether a capability can WORK WITH THIS SYSTEM. They say nothing about whether
its concept is worth having, and the assessments that decide that have failed in the same ways
repeatedly. Repo `CLAUDE.md` §6 is the procedure: concept and every situation it applies to → demand
measured from that population → mechanism and first weakness, downstream included → the smallest
full test in a real situation → the verdict → and, before any "no potential", whether the
evaluation itself was deficient. This is the register of assessment failures that have actually
recurred; a verdict that retires, expires or holds a capability states which of these it checked:

| # | Assessment failure | Seen |
|---|---|---|
| A1 | An invocation count read as demand ("never invoked in 90 days" → "no demand") | role-prompt, strategy-experiments, range-lane-rollout, local-model-profile-trial — 2026-10-04 |
| A2 | "Hand use" or "hold" offered as a verdict, with nothing that triggers the use or checks the hold | role-decomposer, role-adjudicator, live-keepalive-supervisor — 2026-10-04 |
| A3 | A dead or fixture trial scored as a concept verdict instead of redirected | role-decomposer's two trials on Workflows #2884, closed six days earlier; five rows whose only "useful" verdicts were fixture exercises — 2026-09-02..10-04 |
| A4 | A dependency named without the downstream chain traced ("hold until X works") | live-keepalive-supervisor — would not work once role-redirect did — 2026-10-04 |
| A5 | The record of a broken caller read as the record of the concept (a backend pinned to the one that fails; calls on the wrong population) | role-redirect: 760 of 782 calls on healthy lanes, cursor failing 10 of 12 real stalls — 2026-10-02 |
| A6 | Numbers reconstructed instead of measured (after a context summary, or from a declaration) | 8 of 14 decision cards — 2026-10-04 |
| A7 | A verdict that never asked what would make the concept work | every A1–A5 instance |
| A8 | The control arm already carried the treatment: an issue format, a standard brief or an agent default that says the same thing, so the trial compared the instruction twice with the instruction once | deliberate-break-verifier: 292 of 327 usable issue bodies already require a deliberate break (the issue format demands one) — paired replay, 2026-12-10 |
| A9 | A paragraph ABOUT a capability tested in place of its mechanism: the arm told the agent what the capability checks, while the capability is code the arm never ran | deliberate-break-verifier (`local_verify.py`) and runtime-ac-checks (`runtime_ac_gate.py`) — paired replays, 2026-12-10 |
| A10 | A trial that could not reach its bar, or whose pass number counted verdicts rather than usefulness: too few pairs at the measured base rate, a ceiling under the bar, or a bar a capability at exactly that effect passes half the time | repo-playbook, 43 pairs for a +7-point effect; the 14-capability program counted "verdicts from ≥30 pairs" — 2026-12-10..12 |
| A11 | A verdict taken from a value-chain row whose columns were never checked against the capability's own records: a column counting days or another surface's events, a step above its upstream, a grade of `works` from one success anywhere (the row-measurement failures below) | 11 of 52 rows agreed with a reconstruction from their own records; adversarial-review printed acted_on 2 for 31 merged fixes — measurement-integrity program, 2026-12-21 |

**Row-measurement failures (the A11 register).** Each is a way a value-chain row misstates its own
chain. The weekly value-chain section now catches the ones marked *machine*; the rest are checked by
hand in an audit, which states for each row which of them it ruled out.

| # | Failure | Caught by |
|---|---|---|
| M1 | Blind counter: the column's writer cannot see the path the capability runs on (tick-only or once-a-day heartbeats) | *machine*: `invocation_source` marks every row; `ledger` rows are `unverifiable` and never coverage-graded |
| M2 | Mixed units: a downstream count above its upstream | *machine*: `integrity` = `inconsistent`, named per violating pair |
| M3 | Grade = first zero: `works` from one success anywhere | *machine*: `under_reached` |
| M4 | The declared consumer is not the reader of acted_on/outcome | hand; fixed per row with an own-record reader |
| M5 | A caller suppresses the situation and the row shows only the total | hand (split situations by caller) |
| M6 | Advice, docs or comments contradict the code path | hand |
| M7 | A decision cached a number from a defective row and outlives the fix | hand (inventory every citation of the row) |
| M8 | Two readers of one population disagree and nothing compares them | *machine* where a second reader exists (`primary_count`); otherwise hand |
| M9 | A pinned metric raises nothing while situations arrive | hand until weekly row snapshots are kept |
| M10 | A ranking over capabilities compares raw counts of unlike units | *machine*: `capability_improvement` orders by conversion ratio |
| M11 | Use outside the system leaves no event | hand (transcripts, artifacts with no event) |
| M12 | The labels feeding success misfire | hand (sample the labels) |
| M13 | Test or fixture events in the live ledger counted as production | *machine*: `is_test_marked`, excluded in one ledger view and counted beside the row |
| M14 | Demand is a census of a type or of the capability's own runs, not of its situations | hand |
| M15 | The acted-on predicate is true by construction (it cannot fail, or the producer writes it) | hand |
| M16 | Demand counts situations from before the mechanism existed | *machine* where the go-live is recorded (`surface_live`, `coverage_basis`) |
| M17 | One sentinel for "unread" and "read, none qualify" | hand; tests assert counts, never truthiness |
| M18 | A lane hook's hold arm counted as invocation | hand |
| M19 | The row reads a source nothing writes any more | hand |
| M20 | An observer run with zero findings graded not acted on | hand |

The machine half of this rule is the value-chain monitor's `situation_count` / `invocation_count`
split (CLAUDE.md §6) and, for a paired replay, `replay_trial.py preflight`, which measures A8, A9
and A10 from the trial's own inputs and refuses the trial before any agent starts (`run` calls it).
The human half is the six written answers, and the register above is what the repo-audit and
rail-exercise skills check against before concluding. A trial run outside `replay_trial.py` (a
one-off runner) answers A8–A10 with numbers in its pre-registration before it starts.

### Making a capability deliver: the route that worked (2026-12-22)

`adversarial-review` went from 2 uses in about 620 offers to a loop that finds and fixes defects. Each
step below was a separate break, and each fix moved the next number. Walk them in this order for any
capability; the first "no" is the work. Fixing a later step first changes nothing that ships.

| Step | Ask | What it was before → after |
|---|---|---|
| 1. Real items | Did it find something true on past real items, checked by hand? | replayed on merged PRs before it was switched on; later 7 of 8 sampled BLOCKED findings real, 0 false |
| 2. Called by code | Does code call it when the situation happens? An offer to an agent is a "no" | ~620 offers, 2 uses → called by `merge_guard`: 48 of 48 session merges |
| 3. Queue that drains | Does its result become a work item in a queue that already gets worked? A log, a report or a later reader is a "no" | a recorded verdict nobody read → one follow-up issue: 34 filed, 32 closed by a merged fix |
| 4. Whole population | Is every situation covered, whichever path produced it? Count situations from their source, not from the callers | 59 of 183: one lane opted out and other paths never asked → a sweep over GitHub's merge list |
| 5. Own records | Is it counted from its own records, with demand and backlog from ONE function? | 8 heartbeats for 59 runs → panel records; the sweep prints unreviewed and drainable |

What the order costs when it is broken: step 5 was repaired first and changed no result, and step 4
was measured, written down and left for a later decision while two of three high-stakes merges went
unreviewed. So a report that names a break at steps 1 to 4 carries the fix for that break, or the
owner decision it waits on, in the same message.

### The check that would have caught each mode

| Mode | Caught by |
|---|---|
| FM1 completion-as-paperwork | `capability_activation_audit` (reachability), `capability_recurrence_check` (replay) |
| FM2 latched state | break→revert on every blocked verdict; `switch_review` weekly re-raise |
| FM3 dated promises | `capability_admission.commitments()` |
| FM4 prose countermeasures | this file having a test file |
| FM5 convenient denominators | `test_capability_set_coverage.roster()`; `tick_env()` for env-independence |
| FM6 subset answers | `test_capability_set_coverage` — every capability needs a fixture |
| FM7 circular measurement | the activation/recurrence split |
| FM8 tests asserting bugs | fixture-must-not-error assertion; synthetic-fixture rule |
| FM9 wrong tree | mirror re-run after every sync |
| FM10 admitted but unofferable | `capability_admission.req_findable` (requirement 9), plus `capability_advisor.consulting_surfaces()` for the surfaces that strand a binding |
