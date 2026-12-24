#!/usr/bin/env bash
# orchestrate.sh — one orchestrator tick: capacity -> discover -> plan -> dispatch.
#
# SHADOW (default): runs capacity + discovery + `router --dry-run` and PRINTS the plan it
# WOULD execute. NO claims, NO heartbeat, NO dispatch — so it runs ALONGSIDE the live legacy
# lanes without halting them (the heartbeat is what makes the legacy cron yield).
#
# --active: the real tick — reap stale claims, claim targets, write routing-decision.json +
# the orchestrator heartbeat (legacy cron then yields via handoff-prerun's guard), and
# dispatch agents (each releases its claim on exit). Use --active ONLY after:
#   (1) per-repo worktrees are provisioned (else agents run in $HOME — useless), and
#   (2) `vibe` is installed + logged in (the Mistral lane).
# Until then, run shadow to validate planning against live state with zero disruption.
set -euo pipefail
for _arg; do
  case "$_arg" in
    --) break ;;
    -h|--help)
      printf '%s\n' \
        "usage: orchestrate.sh [--active] [-h|--help]" \
        "" \
        "Run one orchestrator tick: capacity -> discover -> plan -> dispatch." \
        "  (default)   Shadow mode: dry-run planning only; no claims, heartbeat, or dispatch." \
        "  --active    Live tick: reap claims, ingest outcomes, and run cadence steps." \
        "  -h, --help  Show this usage message and exit."
      exit 0
      ;;
  esac
done
unset _arg
# Self-locating: code lives in Code/Orchestrator (Dropbox); git checkouts + feedback DB stay LOCAL
# (defaults baked into provision.py/feedback.py). Override with ORCH_DIR.
# The `:-$0` fallback below: bash 5.3 (Homebrew, 2026-09-12) makes BASH_SOURCE[0] an unbound variable under
# `set -u` when the text runs via `bash -c` or stdin (no script file), which is how the recurrence
# check replays this prologue; 3.2 and 5.2 returned "". The fallback keeps the replay evaluating and
# changes nothing for a real run, where BASH_SOURCE[0] is this file.
ORCH_REPO="${ORCH_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)}"
# Canonicalize the parent while preserving the publication link itself. The
# reader helper rewrites command paths under this logical root to its selected
# generation. Relative paths and parent aliases must use that same spelling,
# otherwise exec could reopen a newer shell after the helper releases its lock.
ORCH_REPO="$(cd "$(dirname "$ORCH_REPO")" && pwd -P)/$(basename "$ORCH_REPO")"
# ORCH points at the MODULES, which are not the checkout root any more: a checkout keeps them under
# src/, while the exec mirror is FLAT (orch-sync-mirror.sh copies root-level .py only). Detected,
# never assumed — the same rule paths.py applies in Python, for the same reason: a hardcoded path
# would be right in one tree and wrong in the other, and the mirror is the one launchd runs.
ORCH="$ORCH_REPO/src"
[[ -d "$ORCH" ]] || ORCH="$ORCH_REPO"
# Tools the tick shells out to live outside the default cron/sandbox PATH: ccusage/npx/node
# in homebrew, vibe/cursor-agent in ~/.local|.cursor/bin. Without this, capacity.py can't see
# ccusage → codex/claude read 'unknown' and never get routed.
export PATH="$HOME/.codex/python-bin:/opt/homebrew/bin:$HOME/.local/bin:$HOME/.cursor/bin:$PATH"

# ORCH-ANCHOR: mirror-reader-reentry -------------------------------------------------------------
# Reopen the tick only after acquiring the publisher's shared lock. The helper
# resolves the mirror link once and reopens the physical generation, exporting
# that ORCH_DIR and Python import root to children. Retained generations allow
# publication while this tick runs. During initial real-directory migration the
# shared descriptor stays locked across shell children and exec transitions.
# Bash-c prologue inspection has no script file and must remain read-only.
# Pin before the watchdog, cadence registry, or auth preflight loads any module.
# The pinned tick still checks authentication before heartbeats or dispatch.
if [[ -n "${BASH_SOURCE[0]:-}" ]]; then
  if ! python3 "$ORCH/mirror_reader.py" check "$ORCH_REPO"; then
    exec python3 "$ORCH/mirror_reader.py" run "$ORCH_REPO" /bin/bash "$ORCH_REPO/orchestrate.sh" "$@"
  fi
fi

# gh auth for the launchd/cron context: gh stores its token in the macOS KEYRING, which a
# launchd-spawned process CANNOT read (it works in an interactive Terminal only). Without this,
# every gh call fails silently -> backlog.py falls back to STALE cache and dispatcher's label
# READ returns empty (rails false-negative -> would re-delegate already-assigned items) while the
# label WRITE fails. The legacy lanes solve it via ~/.codex/bin/with-gh-auth.sh; mirror that here.
# No-op for interactive runs (GH_TOKEN unset, gh uses the keyring fine).
if [[ -z "${GH_TOKEN:-}" && -r "$HOME/.codex/credentials/gh_cli_token" ]]; then
  export GH_CONFIG_DIR="${GH_CONFIG_DIR:-$HOME/.config/gh}"
  export GH_TOKEN="$(<"$HOME/.codex/credentials/gh_cli_token")"
  unset GITHUB_TOKEN
fi
# LangSmith API key (owner-provided in Code/Numbers/values.txt, mirrored to credentials). Needed by
# langsmith_direct.py to pull real agent-automation cost/token telemetry from the LangSmith API —
# the path that actually feeds the Brain's cost learning (the GH-artifact producer chain is starved).
if [[ -z "${LANGSMITH_API_KEY:-}" && -r "$HOME/.codex/credentials/langsmith_api_key" ]]; then
  export LANGSMITH_API_KEY="$(<"$HOME/.codex/credentials/langsmith_api_key")"
  export LANGCHAIN_API_KEY="${LANGCHAIN_API_KEY:-$LANGSMITH_API_KEY}"
fi
# Optional research is opt-in after the 2026-08-29 usage audit found repeated four-judge panels on
# recovered missing-spec inputs. ORCH_RESEARCH_ARM=1 enables new launches and guarded followups;
# missing-spec recovery remains objective-only under every setting. See research_usage_guard.py.
export ORCH_RESEARCH_ARM="${ORCH_RESEARCH_ARM:-0}"
# The tick's own remote dispatch lane (agent:* labels + heartbeat). Default OFF since 2026-09-03:
# 14 dispatches in 30 days, none shown to be the labelled agent's work: the 5 credited merges were
# other lanes' work or empty, the 2 PRs closed unmerged were bootstraps whose agent round never
# completed, and 7 labelled issues closed with no PR from the labelled agent (4 delivered by codex
# keepalive or by hand; re-measured 2026-10-04), while keepalive ran 1,239 rounds without it.
export ORCH_DISPATCH_LANE="${ORCH_DISPATCH_LANE:-0}"
# Exploration arm policy: epsilon-greedy (the least-observed same-tier challenger). The two-arm
# `balanced` trial ran 2026-12-08 to 12-22 and ended by owner decision 2026-12-22 ("Replay offline
# first"): thompson-hybrid did not win the replay (capabilities.DECLARED_RETIREMENTS). The lane
# controller (outside this repo) carries the same value for the lanes' own router calls.
export ORCH_EXPLORATION_MODE="${ORCH_EXPLORATION_MODE:-epsilon-greedy}"
# GitHub API rate-budget awareness (IMPROVEMENT_BACKLOG.md #8 P2). The local lanes share ONE gh token,
# so gh-heavy cadence steps can hit the REST search (30/min) / core (5000/hr) budget. ORCH_GH_THROTTLE=1
# turns ON the in-loop pace/defer in durability_sweep/keepalive/langsmith (each a no-op when unset).
# _gh_gate skips a step THIS tick only when its resource is SHED, leaving the stamp untouched so the
# next tick retries. Fail-open: gh_capacity --gate exits 75 ONLY on an explicit SHED; any other outcome
# (ok/low/unknown, or even a gh_capacity error) proceeds, so a broken probe never halts the cadence.
# It also skips when the --active preflight found GitHub unable to answer this tick (_gh_deferred).
export ORCH_GH_THROTTLE="${ORCH_GH_THROTTLE:-1}"
# Adversarial review panel (2026-07-08, audit item 16d): exported ON so the tick's pre-delegation
# panel on HIGH-STAKES closer items would run. Since 2026-10-05 the tick does not examine closer items
# at all (none can be delegated: discovery lists only PRs already carrying agent:*), so nothing the
# tick runs reads this export. The panel runs at merge_guard.py's terminal merge, once per exact head
# (adversarial.review_at_head), and merge_guard reads the flag from the MERGING session's environment.
# Since 2026-10-12 (owner decision after the 33-PR concept test, improvement log item 0) an unset flag
# there means ON as well; 0 is the kill switch. Kept so the owner's setting stays recorded where capability_recurrence_check reads it.
# Advisory: adjudicate-don't-obey — vetoes are flags to verify, never an automatic block.
export ORCH_RUN_ADVERSARIAL_REVIEW="${ORCH_RUN_ADVERSARIAL_REVIEW:-1}"
# No reviewer default: unset means one router-chosen reviewer (adversarial.choose_reviewer). The old
# vibe,gemini default paid two seats for gemini's verdict (vibe vetoed 30 of 33 in the test).
export ORCH_ADVERSARIAL_REVIEWERS="${ORCH_ADVERSARIAL_REVIEWERS:-}"
# Frontend/runtime-AC checks run from sandboxed automation where direct Chromium launch may be blocked.
# Expect an authorized Chrome/Chromium process to be kept alive on this local CDP endpoint; operators can
# override the port/profile by exporting ORCH_FRONTEND_VERIFY_BROWSER_ENDPOINT before invoking the tick.
export ORCH_FRONTEND_VERIFY_BROWSER_ENDPOINT="${ORCH_FRONTEND_VERIFY_BROWSER_ENDPOINT:-http://127.0.0.1:9222}"
# Local GUI keepalive for the endpoint above: the doctor restarts a local Chrome/Chromium CDP process
# after reboot/session cleanup before runtime-AC/frontend checks need it. ON by owner decision
# 2026-12-13 (switch-review question q-ca1addc40a6bae69, answered "on" through AskUserQuestion); it was
# off as operator policy because cron/launchd then opens a GUI browser. ORCH_FRONTEND_VERIFY_START_BROWSER=0
# turns it off again.
export ORCH_FRONTEND_VERIFY_START_BROWSER="${ORCH_FRONTEND_VERIFY_START_BROWSER:-1}"
# Stage-2 evidence bridge (RedirectAgent shadow corpus + role:redirect outcome runs). Turned ON per owner
# so linked-disagreement / role-outcome evidence accumulates every tick instead of stalling. SHADOW-ONLY:
# redirect_sweep never kills, releases claims, delegates, or applies redirect_plan — it only runs
# RedirectAgent to PRODUCE advice and records it (caps: max 3 records/tick, 24h dedupe). Backend=cursor
# (cheapest bucket). Export ORCH_REDIRECT_SWEEP_RECORD_CORPUS=0 to pause. (Was unset → sweep ran
# shadow-only and recorded NO role:redirect rows since ~2026-06-25; this restores accumulation.)
# Consumer: redirect_apply.py merges stalled sweep proposals (source=redirect-sweep-live) into the
# apply candidate list beside the keepalive supervisor plan. Export =0 to pause recording.
# RETIRED 2026-11-28 (owner decision; capability role-redirect retired): default OFF. In 90 days the
# role ran 591 times, 589 of them on lanes that were not stalled, was called on 1 of 26 real stalls,
# and was acted on 0 times; closer-core and opener-core already re-brief and rotate stalled agents.
# The watch sweep below still runs every tick and writes redirect-sweep.json (actionable_count is the
# stall-demand record); only the role calls and corpus rows stop. Restore (not a full revert): see the
# RedirectAgent note in ARCHITECTURE.md; this default goes back to 1.
export ORCH_REDIRECT_SWEEP_RECORD_CORPUS="${ORCH_REDIRECT_SWEEP_RECORD_CORPUS:-0}"
# Unset/auto lets the redirect role router choose its judgment backend.
export ORCH_REDIRECT_SWEEP_BACKEND="${ORCH_REDIRECT_SWEEP_BACKEND:-auto}"
# Typed role activation (bounded, shadow/advisory): Prompt and Decomposer can author
# dispatch context, Triage compares one bounded backlog snapshot, and Adjudicator runs
# only on genuine persisted-evidence disagreement. Deterministic routing/gates remain
# authoritative; each role is capped once per cycle and all accepted/rejected advice is
# retained as causal feedback evidence. Set ORCH_ROLE_SHADOW=0 for the kill switch.
export ORCH_ROLE_SHADOW="${ORCH_ROLE_SHADOW:-1}"
# Redirect apply bootstrap: ARMED per owner 2026-08-21. The Stage-2 gate
# (ready_for_supervised_apply) is a structural deadlock — synced_role_outcomes counts only APPLIED
# advice, so the gate authorising apply required 10 applied outcomes, and the historical route is
# exhausted (124 replays). Armed, redirect_apply.py applies at most ONE authorised plan per day and
# ONLY on a lane shown not live -- a dead pid, or, for a keepalive lane (which has no pid), the
# supervisor's own report that it is stalled -- so no kill ever runs and the apply reduces to
# release-claim + delegate, what the closer/opener rails already do to a dead stalled lane every
# hour. It refuses a live process, a lane of UNKNOWN liveness, a foreign claim, an un-stamped plan, a
# repeat target, and it DISABLES ITSELF the moment the gate deficits close. Until 2026-10-02 a
# missing pid read as dead and the population was every report file ever written: 759 offloads
# judged 30 closed PRs, all "wait". Kill switch: ORCH_REDIRECT_APPLY_BOOTSTRAP=0.
# Arming criterion (machine-checkable) lives in capability_recurrence_check.SWITCH_ON_CRITERIA.
# RETIRED 2026-11-28 (owner decision; capability redirect-apply-bootstrap retired, as its expiry had
# already done on 2026-11-19): default OFF. It never authorised a plan: 591 of 591 apply records were
# refused, and since 2026-10-02 the stage-2 plan has had 0 current candidates. With the flag off,
# `redirect_apply.py --apply` returns at once; --link-outcomes and --status still run and mutate
# nothing. Restore (not a full revert): see the RedirectAgent note in ARCHITECTURE.md.
export ORCH_REDIRECT_APPLY_BOOTSTRAP="${ORCH_REDIRECT_APPLY_BOOTSTRAP:-0}"
# Per authoring decision, not per body: run_prompt_batch consumes one prompt-role
# invocation for the whole batch while each body keeps its own scored role run.
export ORCH_ROLE_MAX_PER_CYCLE="${ORCH_ROLE_MAX_PER_CYCLE:-1}"
# Closer runtime-AC gate (2026-07-08 dormancy disposition: ACTIVATE trial). HARD OPT-IN machine gate —
# fires ONLY on items already carrying a runtime-AC required label OR with a runtime-AC spec file
# (opt-in per issue, low volume). Required active closer/merge work blocks until the gate executes
# and returns PASS. The separate adversarial reviewer panel remains advisory. Shell
# command/non_regression checks stay SEPARATELY gated behind ORCH_RUNTIME_AC_ALLOW_COMMANDS
# (left OFF here) so this never executes an arbitrary agent-authored `command` STRING. Precise scope,
# corrected 2026-08-22: that flag covers the `command` and `non_regression` kinds only (see
# ORCH-ANCHOR: runtime-ac-command-exec-gate). `deliberate_break` runs WITHOUT it — its outer command
# is template-built, and its agent-authored `test_cmd` reaches local_verify via shlex.split with
# shell=False after every shell control character has been rejected. Aligns with the owner
# constraint: prefer machine gates over human review. Export ORCH_RUN_RUNTIME_AC=0 to pause.
export ORCH_RUN_RUNTIME_AC="${ORCH_RUN_RUNTIME_AC:-1}"
# Disposable exact-head executions per keepalive ingest and per post-merge sweep (one flag, read by
# runtime_ac_gate.execution_budget). Three a day measured 9 of 166 shadow specs in a week
# (2026-10-17); twelve covers about half a day's new specs at a few minutes each.
export ORCH_RUNTIME_AC_SHADOW_BUDGET="${ORCH_RUNTIME_AC_SHADOW_BUDGET:-12}"
# Evidence acquisition and the daily range slot are RETIRED (owner decision 2026-12-23;
# capabilities.DECLARED_RETIREMENTS holds the numbers): the feeder routed nothing in its life and the
# slot launched nothing in 90 days. Each switch at 1 re-enables its cadence step
# (cadence_registry `re_enable_env`). The codemod-campaign trial reads neither.
export ORCH_EVIDENCE_ACQUISITION="${ORCH_EVIDENCE_ACQUISITION:-0}"
export ORCH_RANGE_LANE_ROLLOUT="${ORCH_RANGE_LANE_ROLLOUT:-0}"
# ORCH-ANCHOR: strategy-experiment-default. Owner decision 2026-12-06: the experiment producer fields a
# paired-agent strategy arm (implementer + reviewer) beside its single arms on every suitable implement
# subjects. =0 turns it off. It lives HERE, above `_gh_gate()`, because the switch review resolves a
# switch by replaying the prologue only up to `_gh_gate()` (capability_recurrence_check.tick_env): at its
# old place in the experiment-producer block every tick exported =1 while the review printed "unset —
# held off, a decision waiting to be made" (2026-12-10). tests/test_tick_env_inspection_window.py keeps
# every reviewed switch's export inside that window.
export ORCH_STRATEGY_EXPERIMENT="${ORCH_STRATEGY_EXPERIMENT:-1}"
# The --active preflight's verdict for THIS tick (ORCH-ANCHOR: gh-auth-preflight, below), read through
# ONE predicate by _gh_gate and by every GitHub-dependent step that has no budget gate of its own.
# Empty: GitHub answered. Set: it could not (rate-limited, unreachable, or the classifier failed), so
# the step skips with its stamp untouched and the next tick, which measures again, runs it.
_gh_deferred() { [[ -n "${gh_defer_reason:-}" ]]; }
_gh_gate() { if _gh_deferred; then echo "gh_capacity gate[$1]: deferred by the gh preflight" >&2; return 1; fi; local rc=0; python3 "$ORCH/gh_capacity.py" --gate "$1" || rc=$?; [[ "$rc" -ne 75 ]]; }
mode="shadow"; [[ "${1:-}" == "--active" ]] && mode="active"
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] orchestrate tick: $mode"
STAMP_DIR="${ORCH_STATE_DIR:-$HOME/.codex/orchestrator}"; mkdir -p "$STAMP_DIR" 2>/dev/null || true

# --- Per-step kill switch -------------------------------------------------------------------------
# ONE mechanism giving every step a real off-lever, instead of a bespoke ORCH_* flag per capability.
# Added 2026-08-21: the admission gate flagged six capabilities with "nothing can stop it without a
# code change", and six new single-use flags would be six new untested branches on hot paths -- an
# untested kill switch is theatre, because it reports a control nobody has proved works.
#
#   ORCH_DISABLE_STEPS="feature-scan,redirect-sweep"   # comma or space separated
#
# THREE PROPERTIES, each of them the fix for a failure this repo has already paid for:
#  1. IT ANNOUNCES ITSELF EVERY TICK. A silent disable is the latched-gate pattern exactly -- a thing
#     that stays off because nothing says it is off. Every skipped step prints a line, so a disable
#     left in place is visible in the very next log instead of five weeks later.
#  2. IT TOUCHES NO STAMP. Re-enabling makes the step immediately due; the switch defers work, it
#     does not fake completion. (A disable that marked success would silently skip a whole cadence.)
#  3. IT REJECTS UNKNOWN KEYS LOUDLY. `ORCH_DISABLE_STEPS=feature-scanned` would otherwise disable
#     nothing while the operator believes the step is off -- a control that lies is worse than none.
#     Unknown names WARN and are ignored, so a typo can never silently leave a step running.
# Fails toward MOTION: unset, empty or unparseable means nothing is disabled.
# Defined HERE, above every step, because the tick watchdog just below consults it before the
# first step runs; `_warn_unknown_disable_steps` needs the cadence registry, so it is CALLED later.
_step_disabled() {   # $1=step key -> 0 (true) when the operator has disabled it
  local key="$1" raw entry
  raw="${ORCH_DISABLE_STEPS:-}"
  [[ -z "$raw" ]] && return 1
  for entry in ${raw//,/ }; do
    [[ "$entry" == "$key" ]] || continue
    echo "  [disabled] $key skipped by ORCH_DISABLE_STEPS (no stamp touched; re-enable and it runs next tick)"
    return 0
  done
  return 1
}
_warn_unknown_disable_steps() {   # a typo must not read as a working switch
  local raw entry
  raw="${ORCH_DISABLE_STEPS:-}"
  [[ -z "$raw" ]] && return 0
  for entry in ${raw//,/ }; do
    cadence_known "$entry" 2>/dev/null && continue
    [[ "$entry" == "redirect-sweep" ]] && continue      # named tick step, not in the cadence registry
    echo "  WARN: ORCH_DISABLE_STEPS names unknown step '$entry' -- nothing was disabled by it" >&2
  done
}

# ORCH-ANCHOR: tick-watchdog ---------------------------------------------------------------------
# A TICK THAT NEVER ENDS IS A GATE WITH NO DRAIN. launchd starts no tick while one is running, so
# when the tick of 2026-09-26 04:40Z blocked inside bash's own here-document write, every cadence
# after it stopped for five days and twenty hours -- and every line that could have said so runs
# inside the tick. `tick_watchdog.py start` arms an observer OUTSIDE the tick (its own process, its
# own session) before any step runs. Past 90 min for one command or 3 h for the tick it ALERTs into
# this log with the stuck command, its age and the exact `kill` that frees the tick, repeats that
# hourly while it stays stuck, and the next tick's first line says how the previous one ended.
# REPORT-ONLY by the owner's decision (2026-10-02): it signals nothing. Active ticks only -- a
# shadow run is attended. Kill switch: ORCH_DISABLE_STEPS=tick-watchdog.
if [[ "$mode" == "active" && "${ORCH_WATCHDOG_TICK_PID:-}" != "$$" ]]; then
  export ORCH_WATCHDOG_TICK_PID="$$"
  if _step_disabled tick-watchdog; then
    echo "  WARN: tick-watchdog disabled -- nothing watches this tick; a stuck step would hold it and every later tick, because launchd starts no tick while one runs"
  elif ! python3 "$ORCH/tick_watchdog.py" start --state-dir "$STAMP_DIR" --tick-pid "$$"; then
    echo "  WARN: tick-watchdog did not arm -- nothing watches this tick (the line above says why)"
  fi
fi

# --- Log rotation (every tick, cheap, fail-open) -------------------------------------------------
# This tick's own stdout/stderr go to the handoff cron log via launchd's StandardOutPath, and NOTHING
# rotated it: measured 2026-08-21 at 59.8 MB / 1,876,027 lines, 5x the 11.8 MB the hygiene item
# recorded, still growing. An unrotated log is not just disk -- it is the reason "the GC is dead" was
# concluded from a log whose 102 lines were all the same benign error.
#
# COPYTRUNCATE, deliberately: keep the tail in place and truncate the SAME inode rather than
# renaming. launchd reopens StandardOutPath per invocation so a rename would usually be safe, but a
# rename during a running tick silently detaches the writer and the rest of that tick's output is
# lost to a deleted file. Truncating in place cannot do that.
_rotate_log() {  # $1=path  $2=max bytes (default 16MiB)
  local f="$1" cap="${2:-16777216}" sz
  [[ -f "$f" ]] || return 0
  sz="$(wc -c < "$f" 2>/dev/null || echo 0)"
  [[ "$sz" -gt "$cap" ]] || return 0
  gzip -c "$f" > "${f%.log}-$(date +%Y%m%d%H%M).log.gz" 2>/dev/null || return 0
  tail -n 2000 "$f" > "$f.keep" 2>/dev/null && cat "$f.keep" > "$f" && rm -f "$f.keep"
  # Keep the last 8 archives; unbounded archives are the same defect one directory over.
  ls -1t "${f%.log}"-*.log.gz 2>/dev/null | tail -n +9 | while read -r old; do rm -f "$old"; done
  echo "  rotated $(basename "$f") (was $sz bytes)"
}
_rotate_log "$HOME/.codex/handoff/orchestrator-cron.log" "${ORCH_LOG_MAX_BYTES:-16777216}"
for _lg in "$STAMP_DIR"/*.log; do
  [[ -e "$_lg" ]] || continue
  _rotate_log "$_lg" "${ORCH_LOG_MAX_BYTES:-16777216}"
done
unset _lg
# Cadence identity/stamps/days are generated from one typed registry also read by
# observability_dashboard.py. Refuse to run with an unreadable registry: falling
# back to duplicated shell constants would recreate invisible failure stamps.
if ! cadence_shell="$(python3 "$ORCH/cadence_registry.py" shell)"; then
  echo "  ABORT: cadence registry unavailable" >&2
  exit 1
fi
eval "$cadence_shell"
# ORCH-ANCHOR: followup-evidence ---------------------------------------------------------------
# Local collection must survive an auth/capability abort later in this tick.
# Existing launchd cadence owns this observer; no second scheduler or writer.
# This phase is local-only; authentication gates all later reconciliation.
followup_collected=0
if [[ "$mode" == "active" ]] && ! _step_disabled followup-evidence; then
  echo "  [cadence] delayed follow-up evidence (hourly; before preflights)"
  if python3 "$ORCH/followup_evidence.py" --state-dir "$STAMP_DIR" >> "$STAMP_DIR/followup-evidence.log" 2>&1; then
    followup_stamp="$(cadence_stamp followup-evidence)"
    touch "$STAMP_DIR/$followup_stamp"
    followup_collected=1
  else
    echo "  warn: followup-evidence incomplete; retain original writer/evidence and retry next tick; see $STAMP_DIR/followup-evidence.log"
  fi
fi
# ORCH-ANCHOR: gh-auth-preflight ----------------------------------------------------------------
# --active must never act on stale or blind state. With no usable token the rails read labels as
# empty (a false negative) and their writes fail, so a missing or refused credential ABORTS here.
# Shadow skips the check (dry-run, read-only).
#
# "GITHUB CANNOT ANSWER NOW" IS NOT "NOT AUTHENTICATED". `gh auth status`, the check that sat here,
# exits 1 for both: a 403 rate limit, a secondary limit, a 5xx and an unreachable host all print
# "The token in GH_TOKEN is invalid." On 2026-10-02T15:40Z the shared per-user REST budget was spent
# and the tick aborted on a present, valid token. Nothing below this line ran -- no heartbeats, no
# cadence, no monitors -- and the log named the wrong cause. The retained log holds six such aborts
# since 2026-09-22. `gh_capacity.py --auth-preflight` asks with one REAL REST and one REAL GraphQL
# call (never the exempt `rate_limit` endpoint) and exits:
#   0   authenticated: everything runs.
#   75  token present but GitHub cannot answer (rate-limited until <reset>, or unavailable): sets
#       gh_defer_reason. Every GitHub-dependent step then skips this tick through _gh_deferred with
#       its stamp untouched, the local steps run, and the next tick measures again.
#   77  no token, HTTP 401, or a 403 that is not a rate limit: ABORT, as before.
# Any other exit is the classifier failing, so it measured nothing. That defers too, and says so:
# reading "could not measure" as "not authenticated" is the defect this block replaces.
gh_defer_reason=""
if [[ "$mode" == "active" ]]; then
  gh_preflight_rc=0
  gh_preflight_line="$(python3 "$ORCH/gh_capacity.py" --auth-preflight)" || gh_preflight_rc=$?
  case "$gh_preflight_rc" in
    0) echo "  $gh_preflight_line" ;;
    75)
      gh_defer_reason="$gh_preflight_line"
      echo "  $gh_defer_reason"
      ;;
    77)
      echo "  ABORT: $gh_preflight_line;" >&2
      echo "         refusing --active so we don't delegate on stale or blind state." >&2
      exit 1
      ;;
    *)
      gh_defer_reason="gh preflight could not classify (exit $gh_preflight_rc): GitHub-dependent steps defer, local steps run"
      echo "  $gh_defer_reason"
      ;;
  esac
fi

# ORCH-ANCHOR: heartbeat-export ------------------------------------------------------------------
# `capabilities.production_heartbeat` and `daily_heartbeat` are NO-OPS unless
# ORCH_CAPABILITY_HEARTBEATS=1 is in the CHILD process's environment. So this export must sit above
# every heartbeat-emitting producer, or the producer runs and records nothing — and "recorded
# nothing" is indistinguishable from "never ran", which is the silence this whole ledger exists to
# break. Measured 2026-08-22: the export sat BELOW `capacity.py` and the frontend doctor, so
#   * `frontend-verifier` could never accrue a single invocation (the doctor is its only tick
#     caller), making ORCH_FRONTEND_VERIFY_START_BROWSER=1 look like a switch that did not help; and
#   * `windowed-capacity-policy`'s declared cadence "every tick (capacity.build at the top of the
#     tick)" was false — its evidence came only from LATER in-process callers.
# DO NOT cite this block by line number; cite the anchor above. The stored criterion for
# ORCH_FRONTEND_VERIFY_START_BROWSER cited `orchestrate.sh:133`/`:152` and both had rotted to
# 171/190 by the time anyone read them. Enforced by test_heartbeat_ordering.py, which fails if any
# producer that calls production_heartbeat/daily_heartbeat is invoked above this anchor.
#
# Ordering INSIDE this block is also load-bearing and unchanged: validate lifecycle truth FIRST,
# then enable heartbeats. Invalid active declarations are a dispatch blocker — continuing would
# manufacture evidence outside the declared producer/consumer/outcome contract.
if [[ "$mode" == "active" ]]; then
  # Only an invalid row that can dispatch (active or canary) stops the tick; every other invalid row
  # is printed each tick and never holds the cadences shut (capabilities.DISPATCH_BLOCKING_STATES,
  # 2026-12-20: one retired row aborted 12 ticks in a row).
  if ! python3 "$ORCH/capabilities.py" --json validate > "$STAMP_DIR/capability-validation.json"; then
    if ! python3 "$ORCH/capabilities.py" validation-gate --from "$STAMP_DIR/capability-validation.json"; then
      echo "  ABORT: capability lifecycle validation failed; see $STAMP_DIR/capability-validation.json" >&2
      exit 1
    fi
    echo "  WARN: capability validation has errors on rows that cannot dispatch; the tick continues" >&2
  fi
  if [[ "${ORCH_CAPABILITY_HEARTBEATS:-1}" != "1" ]]; then
    echo "  ABORT: active ticks require ORCH_CAPABILITY_HEARTBEATS=1" >&2
    exit 1
  fi
  export ORCH_CAPABILITY_HEARTBEATS=1
fi

# ORCH-ANCHOR: exploration-window-start
# 2026-10-17 owners q-e9950a89551c92a1 / q-1ca1d09d255e987b: 20%, with sample-based extension.
# Fallback source of truth: route_weights_export.EXPLORATION_WINDOW_END.
_orch_exploration_end="$(python3 -c 'import json, sys; end = json.load(open(sys.argv[1]))["end"]; print(end if isinstance(end, str) and len(end) == 8 else "")' \
  "${ORCH_STATE_DIR:-$HOME/.codex/orchestrator}/exploration-window.json" 2>/dev/null || true)"
if [[ ! "$_orch_exploration_end" =~ ^[0-9]{8}$ ]]; then
  _orch_exploration_end=20261117
fi
# Decide current measured counts BEFORE applying the default. Inspection never writes.
# A later full export samples its own fresh clock for current capacity evidence.
_orch_exploration_day="$(date -u +%Y%m%d)"
if [[ -f "${ORCH:-}/route_weights_export.py" ]]; then
  _orch_exploration_as_of="$(date -u +%s)"
  _orch_exploration_operation=--preview-exploration-window
  # A real tick retains its same-tick extension; bash-c inspection is read-only.
  if [[ -n "${BASH_SOURCE[0]:-}" ]]; then
    _orch_exploration_operation=--refresh-exploration-window
  fi
  _orch_exploration_decision="$(python3 "$ORCH/route_weights_export.py" \
    "$_orch_exploration_operation" --as-of "$_orch_exploration_as_of" \
    --state-dir "${ORCH_STATE_DIR:-$HOME/.codex/orchestrator}" 2>/dev/null || true)"
  if [[ "$_orch_exploration_decision" =~ ^([0-9]{8})\ ([0-9]{8})$ ]]; then
    _orch_exploration_end="${BASH_REMATCH[1]}"
    _orch_exploration_day="${BASH_REMATCH[2]}"
  fi
fi
# Only the window default expires; explicit caller overrides remain supported.
if [[ "$_orch_exploration_day" -le "$_orch_exploration_end" ]]; then
  export ORCH_EXPLORATION_RATE="${ORCH_EXPLORATION_RATE:-0.20}"
fi
# ORCH-ANCHOR: exploration-window-end

# ORCH-ANCHOR: experiment-producer-trial — independent of dispatch/research switches.
# Read the trial default without starting it; the first active producer tick starts the clock.
_orch_exp_trial="$(python3 "$ORCH/experiment_producer.py" --trial-defaults)" || {
  echo "  ERROR: experiment producer --trial-defaults failed; defaulting off" >&2
  _orch_exp_trial="0 fail"
}
_orch_exp_end="${_orch_exp_trial%% *}"
_orch_exp_verdict="${_orch_exp_trial#* }"
export ORCH_EXPERIMENT_TRIAL_END="${ORCH_EXPERIMENT_TRIAL_END:-${_orch_exp_end:-0}}"
_orch_exp_default=0
if [[ "$_orch_exp_verdict" == "pending" || "$_orch_exp_verdict" == "pass" ]]; then
  _orch_exp_default=1
fi
export ORCH_EXPERIMENT_PRODUCER="${ORCH_EXPERIMENT_PRODUCER:-$_orch_exp_default}"
export ORCH_EXPERIMENT_RATE_PER_DAY="${ORCH_EXPERIMENT_RATE_PER_DAY:-2}"
# ORCH_STRATEGY_EXPERIMENT (the producer's paired-agent strategy arm) is exported ABOVE `_gh_gate()`,
# beside the other switch defaults: see `ORCH-ANCHOR: strategy-experiment-default`.
unset _orch_exp_trial _orch_exp_end _orch_exp_verdict _orch_exp_default


# ORCH-ANCHOR: heartbeat-producers ---------------------------------------------------------------
# Everything from here down may emit capability heartbeats. Capacity + discovery write only
# orchestrator-owned artifacts (capacity.json/backlog.json); the legacy lanes never read them, so
# this is safe in either mode.
python3 "$ORCH/capacity.py"        >/dev/null 2>&1 || echo "  warn: capacity.py failed (continuing)"
# A provider quota on one tier (gemini's Argon `full`) caps that seat below it for this tick
# instead of shedding the whole seat; every process the tick starts inherits the ceiling.
tier_exports="$(python3 "$ORCH/capacity.py" tier-ceiling-exports 2>/dev/null)" && eval "$tier_exports" \
  || echo "  warn: tier ceilings unavailable (continuing; scoped sheds then cap nothing)"
# Compare the existing shadow role with opener ordering even while dispatch is off.
# This reads GitHub and writes observations only; never labels or delegates a worker.
if [[ "$mode" == "active" && "${ORCH_TRIAGE_SHADOW:-1}" == "1" ]] && ! _gh_deferred; then
  python3 "$ORCH/triage_shadow.py" --backfill >> "$STAMP_DIR/triage-shadow.log" 2>&1 \
    || echo "  warn: triage shadow unavailable; see triage-shadow.log"
  # Its one role invocation replaces the legacy dispatch-loop snapshot for this
  # process, even if someone deliberately enables the tick's worker lane.
  export ORCH_TRIAGE_ROLE_MAX_PER_CYCLE=0
fi
# DISCOVERY FEEDS ONLY THIS TOOL'S OWN DISPATCH LANE, and that lane is shadow by default (assessment
# 2026-09-03, item 1). Measured 2026-09-04..15: 119 shadow ticks planned 0 dispatches; the lanes
# read capacity.json and never backlog.json. So discovery runs only when the lane is live — the
# day-10 verdict was "retire", and this is the retirement: nothing is built, nothing is counted.
if [[ "${ORCH_DISPATCH_LANE:-0}" == "1" ]] && _gh_deferred; then
  # A failed live read falls back to the STALE cache, which the remote tick would then plan from.
  echo "  discovery: SKIPPED — gh deferred by the preflight (backlog.json left as it was)"
elif [[ "${ORCH_DISPATCH_LANE:-0}" == "1" ]]; then
  python3 "$ORCH/backlog.py" --live  >/dev/null 2>&1 || echo "  warn: backlog.py failed (continuing)"
else
  echo "  discovery: skipped (dispatch lane shadow; ORCH_DISPATCH_LANE=1 to run backlog discovery)"
fi
# THE RESEARCH LANE'S OWN FEED (2026-10-12). Discovery above is retired with the dispatch lane, and it
# was the research lane's only input: the lane planned from a backlog last written 2026-09-17 with 0
# issues and printed `no_subject` every tick. This feed is read whatever ORCH_RESEARCH_ARM says, so a
# shadow tick measures real candidates; launching still needs ORCH_RESEARCH_ARM=1. The tick ignores a
# feed older than two hours and prints its status on the TICK-PLAN line.
if _gh_deferred; then
  echo "  research feed: SKIPPED — gh deferred by the preflight (feed left as it was)"
else
  python3 "$ORCH/backlog.py" --research 2>&1 | sed 's/^/  /' || echo "  warn: research feed failed (continuing)"
fi
# ORCH-ANCHOR: frontend-verify-doctor -- the ONLY tick caller of the frontend-verifier capability.
if [[ "${ORCH_FRONTEND_VERIFY_START_BROWSER:-1}" == "1" ]]; then
  if python3 "$ORCH/frontend_verify.py" --doctor --require-browser-endpoint --start-browser >/dev/null 2>&1; then
    :
  else
    echo "  warn: frontend_verify browser endpoint not ready after start attempt (continuing)"
  fi
fi

if [[ "$mode" == "active" ]]; then
  # THE DISPATCH LANE IS SHADOW BY DEFAULT (assessment 2026-09-03, item 1). Claims and the heartbeat
  # exist only to protect this tick's own dispatches; with ORCH_DISPATCH_LANE=0 there are none, so
  # neither runs and the lanes never yield to us. tick.py still runs: it INGESTS keepalive outcomes
  # live (the Brain's evidence) and only PLANS delegation. Announced every tick.
  # THE REMOTE TICK IS WHAT THE gh PREFLIGHT PROTECTS: it reads labels and then applies them, so on a
  # tick GitHub cannot answer it would delegate on a false-negative read, and its ingest would read
  # nothing. Deferred whole: no claims, no heartbeat (the lanes need not yield to a tick that
  # dispatches nothing), no delegation, no ingest. The next tick measures again and runs it.
  if _gh_deferred; then
    echo "  remote tick SKIPPED — gh deferred by the preflight: no claims, no heartbeat, no delegation, no live ingest this tick"
  elif [[ "${ORCH_DISPATCH_LANE:-0}" == "1" ]]; then
    python3 "$ORCH/claims.py" reap     >/dev/null 2>&1 || true
    # Heartbeat so the legacy opener/closer cron lanes YIELD to the orchestrator this tick (stale in 15m).
    printf '{"generated_at": %s, "pid": %s}\n' "$(date +%s)" "$$" > "$HOME/.codex/handoff/orchestrator.json"
  else
    echo "  dispatch lane: shadow (ORCH_DISPATCH_LANE=0) — no claims, no heartbeat; tick ingests live, delegates nothing"
  fi
  # REMOTE model (owner's design): for each backlog item, choose a keepalive agent (reserve-aware) ->
  # apply agent:<X> -> the GitHub keepalive runs it on REMOTE capacity -> ingest the PR outcome into the
  # feedback loop. Local CLI delegation (router.py + dispatcher.py) remains available for bounded local work.
  if ! _gh_deferred; then
    python3 "$ORCH/tick.py" --active --summary   || { echo "  remote tick failed; aborting"; exit 1; }
  fi
  # Experiment follow-up (2026-07-08, audit item 12b follow-through): the tick LAUNCHES A/B/C
  # experiments but nothing ever ran collect/evaluate on them — ZERO tick-* evaluation rows existed
  # (all judge evidence came from manual/backfill campaigns), so the research arm burned implementer
  # capacity with no learning signal. Cap 1 experiment/tick; cheap scan when nothing is eligible.
  # Judge scores AND objective anchors both record inside evaluate(). Per-tick retry is intended
  # (no daily stamp): failures here must not go quiet for a day.
  echo "  [cadence] experiment follow-up (collect+evaluate finished A/B/C runs)"
  # One line with both of the ship gate's numbers (`evaluated N, launchable M`). The JSON went to
  # /dev/null before, which is how a stamp re-touched every hour held every launch for 87 days
  # (2026-07-09 .. 10-04) with nothing in this log to show it.
  followup_line=$(python3 "$ORCH/exp_abcd.py" followup --summary-line 2>/dev/null) || echo "  warn: experiment followup failed (continuing)"
  if [[ -n "${followup_line:-}" ]]; then echo "  $followup_line"; fi
else
  # SHADOW: print what the remote tick WOULD delegate; applies NO labels, no heartbeat, no ingest writes.
  python3 "$ORCH/tick.py" --summary
fi
# ROUNDS: BOTH QUANTITIES, EVERY TICK. Offload runs bound to a research round are the only offload
# evidence the learner can compare (dispatcher.offload research_round=); how many of them are SCORED is
# the drain. Added 2026-09-20, when 3,285 offload runs over four months had zero outcome rows and no
# line anywhere said so. Read-only, never fatal.
python3 "$ORCH/research_subjects.py" rounds-report --headline 2>> "$STAMP_DIR/rounds-report.log" \
  || echo "  ROUNDS: report unavailable — see $STAMP_DIR/rounds-report.log"

# --- Learning cadence (fail-open; safe in BOTH modes — only updates the feedback store) --------------
# Closes the loop "in production" (IMPROVEMENT_BACKLOG.md #1): DAILY durability sweep resolves
# pending->durable/reverted/reopened so the learner's success label is un-gameable; WEEKLY relearn
# re-estimates the VERSIONED route_weights from accumulated outcomes (the router already reads
# current_weights). Stamp-gated so the hourly tick runs them at the right cadence; never breaks the tick.
_due() {
  [[ ! -f "$1" ]] && return 0
  # -1 is the registry's named hourly period; retain whole-day semantics for existing rows.
  if [[ "$2" == "-1" ]]; then
    [[ -n "$(find "$1" -mmin +30 2>/dev/null)" ]]
  else
    [[ -n "$(find "$1" -mtime +"$2" 2>/dev/null)" ]]
  fi
}
# The per-step kill switch (`_step_disabled`, `_warn_unknown_disable_steps`) is defined near the
# top, above the tick watchdog that consults it. The check below needs the cadence registry, so it
# runs here.
_warn_unknown_disable_steps
# --- Declared retirement --------------------------------------------------------------------------
# The OTHER way a step is off: retired by default, declared on its own row in cadence_registry.py
# (`retired`) and generated into `cadence_retired`, which this reads. The inspector and the
# capability ledger read the same row, so never guard a call site with a second copy of the
# condition: the issue-readiness retirement was exactly such a copy, a silent `:` from 2026-09-15,
# while inspect_cadence went on calling the step stale. The kill switch's three properties, for the
# same reasons: it announces itself every tick, it touches no stamp, and the row's re-enable flags
# lift it with the step due at once.
_step_retired() {   # $1=step key -> 0 (true) when the registry retires it and no re-enable flag holds
  local why
  why="$(cadence_retired "$1")" || return 1
  echo "  [retired] $1 skipped: $why (no stamp touched)"
  return 0
}

_cadence_due() { local stamp; stamp="$(cadence_stamp "$1")" || return 2; _step_disabled "$1" && return 1; _step_retired "$1" && return 1; _due "$STAMP_DIR/$stamp" "$(cadence_days "$1")"; }
# item 10 (2026-07-08 audit): a FAILING daily/weekly step used to retry EVERY hourly tick forever
# (its success stamp never lands, so _due stays true -- observed: 183 hourly langsmith retries
# burning gh budget and burying real warns). Failures now back off on their own stamp: after a
# failed attempt the step waits ORCH_CADENCE_RETRY_HOURS (default 6) before retrying, and
# >= ORCH_CADENCE_ALERT_FAILS (default 3) consecutive failures print an ALERT line so chronic
# breakage is visible instead of buried. gh-budget SKIPs touch NEITHER stamp (capacity != failure).
_attempt_ok() {  # $1=step key -> ok to attempt when no recent failed attempt
  cadence_known "$1" || { echo "  ABORT: unknown cadence step $1" >&2; return 2; }
  local f="$STAMP_DIR/.fail-$1"
  [[ ! -f "$f" ]] && return 0
  [[ -n "$(find "$f" -mmin +"$(( ${ORCH_CADENCE_RETRY_HOURS:-6} * 60 ))" 2>/dev/null)" ]]
}
_mark_ok()   { rm -f "$STAMP_DIR/.fail-$1" 2>/dev/null || true; }
_mark_success() { local stamp; stamp="$(cadence_stamp "$1")" || return 2; touch "$STAMP_DIR/$stamp"; _mark_ok "$1"; }
_mark_fail() {  # $1=step key, $2=optional hint
  local f="$STAMP_DIR/.fail-$1" n=1
  [[ -f "$f" ]] && n=$(( $(cat "$f" 2>/dev/null || echo 0) + 1 ))
  echo "$n" > "$f"
  echo "  warn: $1 failed (consecutive=$n; retry in ${ORCH_CADENCE_RETRY_HOURS:-6}h${2:+; $2})"
  if (( n >= ${ORCH_CADENCE_ALERT_FAILS:-3} )); then
    echo "  ALERT: cadence step $1 has failed $n consecutive attempts -- needs owner attention"
  fi
}
# Reconcile only after auth and the active-tick admission checks above. The
# original local observation is reused; no second ledger/source poll occurs.
if [[ "$mode" == "active" && "${followup_collected:-0}" == "1" ]] && ! _gh_deferred; then
  if ! python3 "$ORCH/followup_evidence.py" --state-dir "$STAMP_DIR" --reconcile >> "$STAMP_DIR/followup-evidence.log" 2>&1; then
    echo "  warn: followup-evidence publication pending; local observation and frozen acknowledgment retained; retry next tick"
  fi
fi
# Activation is a machine invariant, not a feature-maturity claim. On every active tick, persist
# expiry transitions, validate all declared capabilities, and regenerate the operator inventory
# from the local lifecycle ledger. Invalid active declarations alert but do not hide the rest of
# the learning cadence; the JSON artifact preserves the exact missing lifecycle edge.
if [[ "$mode" == "active" ]]; then
  echo "  [cadence] capability lifecycle sweep + validation"
  capability_validation_tmp="$STAMP_DIR/capability-validation.json.tmp"
  python3 "$ORCH/capabilities.py" sweep >> "$STAMP_DIR/capability-lifecycle.log" 2>&1 || \
    echo "  warn: capability expiry sweep failed (continuing; see $STAMP_DIR/capability-lifecycle.log)"
  capability_validation_rc=0
  python3 "$ORCH/capabilities.py" --json validate > "$capability_validation_tmp" 2>> "$STAMP_DIR/capability-lifecycle.log" || \
    capability_validation_rc=$?
  if [[ -s "$capability_validation_tmp" ]]; then
    mv "$capability_validation_tmp" "$STAMP_DIR/capability-validation.json"
  else
    rm -f "$capability_validation_tmp"
  fi
  if python3 "$ORCH/capabilities.py" inventory > "$STAMP_DIR/capability-inventory.md.tmp" 2>> "$STAMP_DIR/capability-lifecycle.log"; then
    mv "$STAMP_DIR/capability-inventory.md.tmp" "$STAMP_DIR/capability-inventory.md"
  else
    rm -f "$STAMP_DIR/capability-inventory.md.tmp"
    capability_validation_rc=1
  fi
  if (( capability_validation_rc == 0 )); then
    _mark_ok capability-lifecycle
  else
    _mark_fail capability-lifecycle "see $STAMP_DIR/capability-validation.json"
  fi
fi
# Pattern-to-capability compiler cadence: export only accepted, redacted-safe completion episodes
# and mine them into a durable candidate/tombstone state. This is read-only from the Brain's
# perspective; the state/report artifacts are local operator evidence. A failed run backs off and
# remains visible instead of silently starving continuous learning.
# Weekly rail-exercise cadence (PR #207). Placed HERE, after the cadence helpers above are defined:
# it first lived at the heartbeat-producers anchor, ~100 lines before _cadence_due(), so bash printed
# `_cadence_due: command not found` on every tick and the step never ran (2026-09-04..13).
# RETIRED 2026-12-20 by owner decision: the contracts run in CI (tests/test_rail_contracts.py); the
# `retired` field on this step's cadence_registry row skips it (ORCH_RAIL_EXERCISE_CADENCE=1 lifts it).
if _cadence_due rail-exercise && _attempt_ok rail-exercise; then
  echo "  [cadence] rail exercise contracts (weekly shadow)"
  rail_exercise_args=(--json)
  if [[ "${ORCH_RAIL_EXERCISE_RECORD:-0}" == "1" ]]; then rail_exercise_args+=(--record); fi
  if python3 "$ORCH/rail_exercise.py" "${rail_exercise_args[@]}" > "$STAMP_DIR/rail-exercise-report.json"; then
    _mark_success rail-exercise
  else
    _mark_fail rail-exercise
  fi
fi

# Layer 3 evidence acquisition. Retired 2026-12-23 (runs only with ORCH_EVIDENCE_ACQUISITION=1): it computes which
# evidence-starved capability it would feed, reads the backlog as candidates only when one is
# feedable (`--candidates-from-backlog`), and writes `routed` into the plan for that capability's
# consumer: the range-rollout step below passes `--evidence-plan` and acts on it first. The tick line
# prints short / held / feedable / candidates / fed / routed and names every held capability with
# what would clear it, so "nothing happened" is a stated number rather than an absent line -- the
# whole lesson of the pattern-miner outage.
#
# NO HERE-DOCUMENTS IN THIS SCRIPT. Each summary line below comes from a `tick-line` subcommand of
# the module that owns the artifact, the same shape agent-switches already had. Homebrew bash 5.3
# writes a small here-document (up to 64 KiB) into a pipe, in one call, BEFORE the reading command
# starts, so the writer is the reader's own process. macOS starts a pipe at 512 bytes and grows it
# only while system-wide pipe memory is below its limit. When it cannot grow, any document over 512
# bytes blocks its writer forever. That happened to the 677-byte pattern-miner summary on
# 2026-09-26 04:40Z, and the tick held for 141 hours with no step failing and no ALERT.
# tests/test_orchestrate_no_heredoc.py fails on any here-document or here-string here.
if _cadence_due evidence-acquisition && _attempt_ok evidence-acquisition; then
  echo "  [cadence] evidence acquisition (daily; Layer 3; retired unless ORCH_EVIDENCE_ACQUISITION=1)"
  evidence_args=(--json --candidates-from-backlog --write "$STAMP_DIR/evidence-acquisition-plan.json")
  if [[ -n "${gh_defer_reason:-}" ]]; then evidence_args+=(--gh-defer-reason "$gh_defer_reason"); fi
  if python3 "$ORCH/evidence_acquisition.py" "${evidence_args[@]}" \
       > "$STAMP_DIR/evidence-acquisition.log" 2>&1; then
    python3 "$ORCH/evidence_acquisition.py" tick-line --plan "$STAMP_DIR/evidence-acquisition-plan.json" || true
    _mark_success evidence-acquisition
  else
    _mark_fail evidence-acquisition "see $STAMP_DIR/evidence-acquisition.log"
  fi
fi
if _cadence_due pattern-miner && _attempt_ok pattern-miner; then
  echo "  [cadence] completion-event export + pattern-to-capability mining (daily)"
  # Keep the JSONL suffix on the temporary path so the miner selects its
  # line-oriented parser before the atomically published final artifact.
  pattern_events_tmp="$STAMP_DIR/completion-events.tmp.jsonl"
  pattern_state="$STAMP_DIR/pattern-miner-state.json"
  pattern_status="$STAMP_DIR/pattern-miner-status.json"
  pattern_inventory="$STAMP_DIR/pattern-miner-inventory.json"
  if python3 "$ORCH/feedback.py" completion-events --jsonl --limit "${ORCH_PATTERN_MINER_RUN_LIMIT:-1000}" > "$pattern_events_tmp" && \
     python3 "$ORCH/pattern_miner.py" run --events "$pattern_events_tmp" --state "$pattern_state" \
       --status-out "$pattern_status" --inventory-out "$pattern_inventory" > "$STAMP_DIR/pattern-miner.log" 2>&1; then
    mv "$pattern_events_tmp" "$STAMP_DIR/completion-events.jsonl"
    # LEGIBILITY. Exit code alone said "ran"; it could not say "mined". A run that accepted 0 of
    # 1784 events called _mark_success and printed a checkmark, which is how a dead miner looked
    # healthy for 43 days while ALERTing every 6h into an unread log. The step still succeeds when
    # it RAN -- conflating "the miner is broken" with "the input carries no research subject" is
    # the same mistake in the other direction -- but the line now carries the numbers, so the log
    # is a diagnosis instead of a checkmark. Blocking and drainable quantity in one place.
    python3 "$ORCH/pattern_miner.py" tick-line --status "$pattern_status" || true
    _mark_success pattern-miner
  else
    rm -f "$pattern_events_tmp"
    _mark_fail pattern-miner "see $STAMP_DIR/pattern-miner.log"
  fi
fi
# Fleet-native work shapes (daily). Re-keys pattern mining to the population that exists: merged fleet
# PRs grouped by commit type, label family and the path classes they touched, with broke-later, hours to
# merge, cost and commit count per shape and agent (bot and owner rows excluded). Consumers: the
# advisor's repeated_pattern precondition (codemod-campaign is offered where a shape recurs across
# repos, not on a title keyword) and the periodic report's FLEET-SHAPES lines. One GraphQL read per 40
# PRs, cached per PR. Kill switch: ORCH_DISABLE_STEPS=fleet-shapes.
if _cadence_due fleet-shapes && _attempt_ok fleet-shapes; then
  if _gh_gate graphql; then
    echo "  [cadence] fleet work shapes (daily; merged agent PRs by commit type, labels, path classes)"
    if python3 "$ORCH/fleet_shapes.py" run --state-dir "$STAMP_DIR" --json > "$STAMP_DIR/fleet-shapes.log" 2>&1; then
      python3 "$ORCH/fleet_shapes.py" tick-line --state-dir "$STAMP_DIR" || true
      _mark_success fleet-shapes
    else
      _mark_fail fleet-shapes "see $STAMP_DIR/fleet-shapes.log"
    fi
  else echo "  [cadence] fleet work shapes SKIPPED — gh graphql budget shed or gh deferred (stamp untouched; retry next tick)"; fi
fi
# The adversarial panel's reach (hourly). merge_guard starts a panel for the merges that ask it to;
# this starts one for every other high-stakes fleet merge, whichever lane made it, newest first and
# detached. Its line prints the backlog and how much of it is drainable. A BLOCKED verdict files one
# follow-up issue. Kill switches: ORCH_DISABLE_STEPS=adversarial-sweep, ORCH_RUN_ADVERSARIAL_REVIEW=0.
if [[ "$mode" == "active" ]] && _cadence_due adversarial-sweep && _attempt_ok adversarial-sweep; then
  if _gh_gate graphql; then
    echo "  [cadence] adversarial sweep (hourly; a panel for each unreviewed high-stakes merge)"
    if python3 "$ORCH/adversarial_sweep.py" > "$STAMP_DIR/adversarial-sweep.log" 2>&1; then
      sed 's/^/  /' "$STAMP_DIR/adversarial-sweep.log"
      _mark_success adversarial-sweep
    else
      _mark_fail adversarial-sweep "see $STAMP_DIR/adversarial-sweep.log"
    fi
  else echo "  [cadence] adversarial sweep SKIPPED — gh graphql budget shed or gh deferred (stamp untouched; retry next tick)"; fi
fi
# Paired agent-switch observations (daily). The delegation policy switches agents on agent:auto PRs
# after two rounds without progress; nothing recorded the pair. This reads each keepalive PR's agent
# label timeline and commit dates (one GraphQL read per 25 PRs, cached per PR), writes every from->to
# switch to the Brain table agent_switches with commits before/after and the terminal outcome, and
# reports the base rate. Kill switch: ORCH_DISABLE_STEPS=agent-switches.
# SAMPLING RETIRED 2026-09-22: the opener now labels every PR it creates agent:auto at creation (owner
# decision, so the route weights are consumed on auto stalls), which left the hashed sample no eligible
# population (candidates: 0 on every tick) and no untreated arm to compare against. The `sample` step
# and ORCH_AUTO_SWITCH_SAMPLE_RATE are gone; `run` below is the measurement.
# POLICY SWITCHES 2026-09-23: the delegation policy never relabels; it records each switch only in the
# keepalive state marker's delegation_log. The same GraphQL read now also takes the latest marker from
# a trusted writer, and each entry lands as a source=policy row carrying its delegation_source
# (route_weights | static | unknown). The SWITCHES line comes from agent_switches.py itself, the same
# phrase the periodic report prints, so the two cannot disagree about the route-weights count.
if _cadence_due agent-switches && _attempt_ok agent-switches; then
  if _gh_gate graphql; then
    echo "  [cadence] agent switches (daily; paired observations from label timelines and keepalive delegation logs)"
    if python3 "$ORCH/agent_switches.py" run --state-dir "$STAMP_DIR" --json > "$STAMP_DIR/agent-switches.log" 2>&1; then
      python3 "$ORCH/agent_switches.py" tick-line --state-dir "$STAMP_DIR" || true
      _mark_success agent-switches
    else
      _mark_fail agent-switches "see $STAMP_DIR/agent-switches.log"
    fi
  else echo "  [cadence] agent switches SKIPPED — gh graphql budget shed or gh deferred (stamp untouched; retry next tick)"; fi
fi
# Every tick: classify active local claims and persist redirect/decompose advisories.
# SHADOW-ONLY: redirect_sweep.py never kills, releases claims, delegates, or applies redirect_plan.
if _step_disabled redirect-sweep; then :; else
echo "  [cadence] redirect watch sweep (shadow-only, no live action)"
redirect_sweep_args=(--write "$STAMP_DIR/redirect-sweep.json")
# Optional evidence bridge for IMPROVEMENT_BACKLOG.md #5. When explicitly enabled, the sweep dispatches
# RedirectAgent on capped actionable redirect/decompose reports and appends shadow corpus rows. It still
# never kills, releases claims, delegates replacement work, or applies redirect_plan.
if [[ "${ORCH_REDIRECT_SWEEP_RECORD_CORPUS:-0}" == "1" ]]; then
  redirect_sweep_args+=(--record-corpus --dispatch-redirect-agent)
  [[ -n "${ORCH_REDIRECT_SWEEP_BACKEND:-}" ]] && redirect_sweep_args+=(--backend "$ORCH_REDIRECT_SWEEP_BACKEND")
  [[ -n "${ORCH_REDIRECT_SWEEP_ACTIONS:-}" ]] && redirect_sweep_args+=(--shadow-actions "$ORCH_REDIRECT_SWEEP_ACTIONS")
  [[ -n "${ORCH_REDIRECT_SWEEP_MAX_RECORDS:-}" ]] && redirect_sweep_args+=(--max-shadow-records "$ORCH_REDIRECT_SWEEP_MAX_RECORDS")
  [[ -n "${ORCH_REDIRECT_SWEEP_DEDUPE_HOURS:-}" ]] && redirect_sweep_args+=(--dedupe-hours "$ORCH_REDIRECT_SWEEP_DEDUPE_HOURS")
  [[ -n "${ORCH_REDIRECT_SHADOW_CORPUS:-}" ]] && redirect_sweep_args+=(--corpus "$ORCH_REDIRECT_SHADOW_CORPUS")
fi
if python3 "$ORCH/redirect_sweep.py" "${redirect_sweep_args[@]}" >> "$STAMP_DIR/redirect-sweep.log" 2>&1; then :; else echo "  warn: redirect_sweep failed (continuing; see $STAMP_DIR/redirect-sweep.log)"; fi
fi   # end: _step_disabled redirect-sweep
# Where the keepalive supervisor's Stage-2 artifacts live, defined ONCE: the plan step below writes
# them and the redirect apply step reads them, and its candidate population IS this plan. It read
# the report directory instead until 2026-10-02 -- nothing prunes that directory, so it judged 30
# closed PRs a day, one metered offload each.
stage2_plan_json="${ORCH_KEEPALIVE_STAGE2_PLAN_JSON:-$STAMP_DIR/keepalive-supervisor-stage2-plan.json}"
stage2_report_dir="${ORCH_KEEPALIVE_STAGE2_REPORT_DIR:-$STAMP_DIR/keepalive-supervisor-stage2}"
if _cadence_due keepalive-stage2-plan && _attempt_ok keepalive-stage2-plan; then
  if _gh_gate search && _gh_gate core; then
    echo "  [cadence] keepalive supervisor Stage 2 live plan (daily; read-only surfacing)"
    stage2_plan_tmp="$stage2_plan_json.tmp"
    stage2_backend="${ORCH_KEEPALIVE_STAGE2_BACKEND:-cursor}"
    mkdir -p "$(dirname "$stage2_plan_json")" "$stage2_report_dir" 2>/dev/null || true
    if python3 "$ORCH/keepalive_supervisor.py" --stage2-plan --stage2-backend "$stage2_backend" --write-report-dir "$stage2_report_dir" --json > "$stage2_plan_tmp"; then
      mv "$stage2_plan_tmp" "$stage2_plan_json"
      _mark_success keepalive-stage2-plan
    else
      rm -f "$stage2_plan_tmp"
      _mark_fail keepalive-stage2-plan
    fi
  else echo "  [cadence] keepalive Stage 2 live plan SKIPPED — gh budget shed or gh deferred (stamp untouched; retry next tick)"; fi
fi
if _cadence_due keepalive-ingest && _attempt_ok keepalive-ingest; then
  if _gh_gate core; then
    echo "  [cadence] keepalive outcome ingest (daily; source=keepalive agent + non-agent PRs into the Brain)"
    if python3 "$ORCH/keepalive_outcomes.py" --lookback-days 7 --include-non-agent >> "$STAMP_DIR/keepalive-ingest.log" 2>&1; then _mark_success keepalive-ingest; else _mark_fail keepalive-ingest "see $STAMP_DIR/keepalive-ingest.log"; fi
  else echo "  [cadence] keepalive ingest SKIPPED — gh core budget shed or gh deferred (stamp untouched; retry next tick)"; fi
fi
if _cadence_due local-outcomes-ingest && _attempt_ok local-outcomes-ingest; then
  if _gh_gate core; then
    echo "  [cadence] local delegate outcome ingest (daily; orchestrator/issue-N PR branches into the Brain)"
    # Log like keepalive-ingest above. This step emits exactly the diagnostics needed to tell a
    # healthy "nothing to ingest" from a stuck join — pending/recorded/skipped plus per-run
    # skipped_details — and used to send all of it to /dev/null, so a run that exited 0 while
    # ingesting nothing was indistinguishable from one that ingested everything (2026-08-09).
    if python3 "$ORCH/outcomes.py" --mode local >> "$STAMP_DIR/local-outcomes-ingest.log" 2>&1; then _mark_success local-outcomes-ingest; else _mark_fail local-outcomes-ingest "see $STAMP_DIR/local-outcomes-ingest.log"; fi
  else echo "  [cadence] local outcomes ingest SKIPPED — gh core budget shed or gh deferred (stamp untouched; retry next tick)"; fi
fi
if _cadence_due capability-outcome-bridge && _attempt_ok capability-outcome-bridge; then
  # Propagate run outcomes into the capability ledger. Without this, capabilities record that they
  # RAN but never how the work turned out, so every gate reads as starved (2026-08-09: only 2 of 33
  # capabilities had any outcome_links while the Brain held 3,825 outcomes). No gh calls — pure
  # local join — so it needs no budget gate. Idempotent: safe to re-run.
  echo "  [cadence] capability outcome bridge (daily; run outcomes -> capability ledger)"
  if python3 "$ORCH/capability_outcome_bridge.py" >> "$STAMP_DIR/capability-outcome-bridge.log" 2>&1; then _mark_success capability-outcome-bridge; else _mark_fail capability-outcome-bridge "see $STAMP_DIR/capability-outcome-bridge.log"; fi
fi
if _cadence_due redirect-apply-link && _attempt_ok redirect-apply-link; then
  # The consumer redirect_plan.apply_plan never had. TWO parts, and no budget gate, but --apply reaches
  # GitHub through the delegation it runs, so the step defers with the gh preflight (below):
  #   --link-outcomes  ALWAYS ON, mutates nothing: for every redirect role run whose stamped
  #                    dispatch reached a terminal outcome, append the corpus outcome link. This is
  #                    what makes synced_role_outcomes climb without an owner running link-outcome
  #                    by hand (5 links in ~2 months under the manual design).
  #   --apply          self-gated on ORCH_REDIRECT_APPLY_BOOTSTRAP (armed by default 2026-08-21 to
  #                    2026-11-28, OFF since its retirement; see its export at the top of this
  #                    script). With the flag off it
  #                    returns immediately and spends no offload. Armed, it screens the
  #                    supervisor's CURRENT candidates (the stage-2 plan, never the report
  #                    directory) for free, judges only what passes -- a lane shown not live, not
  #                    recommended wait/collect, not already judged on identical input -- at most
  #                    3 role runs, applies at most one authorised plan per day, and disarms itself
  #                    once the Stage-2 deficits close. Each run prints offloads spent beside the
  #                    candidates that could still be authorised. See SWITCH_ON_CRITERIA in
  #                    capability_recurrence_check.py for the machine-checkable arming condition.
  if _gh_deferred; then
    # --apply DELEGATES: it releases a claim, then `dispatcher.py delegate` provisions from GitHub and
    # reads labels and claims there. Armed by default, so never on a tick GitHub cannot answer. The
    # step is one stamp, so the local --link-outcomes waits the tick too.
    echo "  [cadence] redirect apply/link SKIPPED — gh deferred by the preflight (stamp untouched; retry next tick)"
  else
    echo "  [cadence] redirect apply/link (daily; link applied-redirect outcomes, then self-gated apply)"
    redirect_apply_ok=1
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] redirect apply/link" >> "$STAMP_DIR/redirect-apply.log"
    python3 "$ORCH/redirect_apply.py" --link-outcomes >> "$STAMP_DIR/redirect-apply.log" 2>&1 || redirect_apply_ok=0
    python3 "$ORCH/redirect_apply.py" --apply --stage2-plan "$stage2_plan_json" --report-dir "$stage2_report_dir" >> "$STAMP_DIR/redirect-apply.log" 2>&1 || redirect_apply_ok=0
    python3 "$ORCH/redirect_apply.py" --status --stage2-plan "$stage2_plan_json" --report-dir "$stage2_report_dir" >> "$STAMP_DIR/redirect-apply.log" 2>&1 || true
    if [[ "$redirect_apply_ok" == "1" ]]; then _mark_success redirect-apply-link; else _mark_fail redirect-apply-link "see $STAMP_DIR/redirect-apply.log"; fi
  fi
fi
# Owner goals are independent of a Sunday task firing. Reconcile on recovery too:
# limiting filing to exit 3 would leave every recovered issue open forever.
if _cadence_due feature-goals && _attempt_ok feature-goals; then
  if _gh_gate graphql && _gh_gate core; then
    echo "  [cadence] feature goals (daily; report and reconcile goal-drift issues)"
    feature_goals_rc=0
    python3 "$ORCH/feature_goals.py" --check --file-drift-issues > "$STAMP_DIR/feature-goals.log" 2>&1 || feature_goals_rc=$?
    if [[ "$feature_goals_rc" == "0" || "$feature_goals_rc" == "3" ]]; then
      _mark_success feature-goals
    else
      _mark_fail feature-goals "see $STAMP_DIR/feature-goals.log"
    fi
  else echo "  [cadence] feature goals SKIPPED — gh deferred (stamp untouched)"; fi
fi
if _cadence_due switch-review && _attempt_ok switch-review; then
  # Held switches must be revisited, not forgotten. ORCH_RANGE_LANE_ROLLOUT was turned on
  # 2026-07-08, reviewed 07-15, extended to 07-22 — and then silently ended up off with no recorded
  # decision. This re-raises (a) a switch held off whose precondition is recorded, and (b) a switch
  # that is ON but whose capability logged no invocation in a week, which is the range-lane failure
  # mode exactly. Questions are non-blocking and auto-ratify to "keep the current position".
  echo "  [cadence] switch review (weekly; held + on-but-idle switches)"
  # Process mode: this process's environment IS the tick's, exported above. Without it the review
  # resolves each switch as a reader outside the tick must, by executing this prologue again in bash.
  # Also the readable report, which a capability verdict cites (CLAUDE.md §6). With the JSON alone
  # format_report never ran here, so the value-chain section reached no reader (2026-10-12).
  switch_args=(--json --env process --text-out "$STAMP_DIR/switch-review.md")
  # Capabilities not succeeding on preliminary evidence become owner questions (at most 2 a week,
  # auto-expiring); the session-start owner-question surface (feedback.py questions --session-start)
  # lists them first, by docs/CAPABILITY_IMPROVE_PROCEDURE.md.
  # ORCH_CAPABILITY_IMPROVE=0 turns the check off (owner direction, 2026-12-04).
  switch_args+=(--raise-improvement)
  # Settle renewal conditions before auto-renew (2026-12-07). Only this caller writes them to the
  # real ledger; any other run of switch_review reads them without writing.
  switch_args+=(--settle-renewal-conditions)
  # Switch questions are ON by default (owner decision, 2026-12-06): since #1592 a question goes
  # out only when it can change something (ON but idle, or a criterion met or possibly met), about
  # 3 one-off questions and then ~3 a quarter, each auto-expiring. ORCH_SWITCH_REVIEW=0 turns it off.
  # switch_review reads the flag at import, so the child gets it exported.
  export ORCH_SWITCH_REVIEW="${ORCH_SWITCH_REVIEW:-1}"
  [ "$ORCH_SWITCH_REVIEW" = "1" ] && switch_args+=(--raise)
  # Main-model changes on live work (owner decision 2026-12-23): refreshed first, so the review reads
  # this week's verdicts. A clear drop becomes one issue; nothing switches by itself.
  if python3 "$ORCH/model_change_review.py" --write >> "$STAMP_DIR/instrument-findings.log" 2>&1; then
    python3 "$ORCH/instrument_findings.py" reconcile --instrument model-change-review \
      >> "$STAMP_DIR/instrument-findings.log" 2>&1 || echo "  [warn] instrument findings (model change) failed; see instrument-findings.log"
  else
    echo "  [warn] main-model comparison failed; see instrument-findings.log"
  fi
  if python3 "$ORCH/switch_review.py" "${switch_args[@]}" \
       > "$STAMP_DIR/switch-review.json" 2>> "$STAMP_DIR/switch-review.log"; then
    _mark_success switch-review
    # EVERY value-chain row whose chain is inconsistent (a step above its upstream, or two readers
    # disagreeing) becomes one agent issue for its READER (owner decision 2026-12-22); an improvement
    # question about it waits meanwhile (F5, 2026-12-21). Closes when the row is consistent.
    # ORCH_INSTRUMENT_FINDING_ISSUES=0 turns it off; its failure never fails this step.
    python3 "$ORCH/instrument_findings.py" reconcile --instrument value-chain-monitor \
      >> "$STAMP_DIR/instrument-findings.log" 2>&1 || echo "  [warn] instrument findings (value chain) failed; see instrument-findings.log"
  else
    _mark_fail switch-review "see $STAMP_DIR/switch-review.log"
  fi
fi
if _cadence_due renewal-conditions && _attempt_ok renewal-conditions; then
  # A ledger hold ends when its completion condition completes, whatever its date: the owner's rule
  # that a date is only a stop rule. The 13 renewals of 2026-10-04 all waited for 2027-01-02, rows
  # whose measure had completed included. Its first run (no stamp yet) is the first tick after the
  # deploy, and it attaches those 13 measures once. Reads the Brain read-only and the program
  # artifacts; writes only the ledger rows it settles. ORCH_RENEWAL_CONDITIONS=0: read-only.
  echo "  [cadence] renewal conditions (daily; settle ledger holds whose condition completed)"
  if python3 "$ORCH/renewal_conditions.py" --apply --json \
       --line-out "$STAMP_DIR/renewal-conditions.log" \
       > "$STAMP_DIR/renewal-conditions.json" 2>> "$STAMP_DIR/renewal-conditions.log"; then
    _mark_success renewal-conditions
  else
    _mark_fail renewal-conditions "see $STAMP_DIR/renewal-conditions.log"
  fi
fi
if _cadence_due coverage-testgen-trigger && _attempt_ok coverage-testgen-trigger; then
  # THE CADENCE ROW IS NOT THE CALLER. `cadence_registry.CADENCE_STEPS` describes a step; this
  # block is what runs it, and registering the row without writing this left the ledger claiming a
  # caller that did not exist -- caught by capability_activation_audit as `entrypoint_no_caller`,
  # which is this repository's founding defect wearing the costume of a completed obligation.
  #
  # Reads each repo's combined coverage and decides whether it buys a testgen invocation: below 90
  # the machine acts, below 85 the owner is told ONCE, on the crossing. Default-OFF behind
  # ORCH_COVERAGE_TESTGEN, so an unset flag decides nothing and says so.
  echo "  [cadence] coverage testgen trigger (weekly; below 90 writes, below 85 warns on a fall)"
  if python3 "$ORCH/coverage_testgen_trigger.py" --json \
       --repo "${ORCH_COVERAGE_REPO:-stranske/Orchestrator}" \
       --coverage-json "${ORCH_COVERAGE_REPORT:-$ORCH_REPO/coverage.json}" \
       --repo-path "${ORCH_COVERAGE_REPO_PATH:-$ORCH_REPO}" \
       > "$STAMP_DIR/coverage-testgen-trigger.json" 2>> "$STAMP_DIR/coverage-testgen-trigger.log"; then
    _mark_success coverage-testgen-trigger
  else
    _mark_fail coverage-testgen-trigger "see $STAMP_DIR/coverage-testgen-trigger.log"
  fi
fi
# Weekly: DOES each capability fire, and did one stop? The can-fire audit and `capabilities usage`
# are both snapshots; nothing stored firing history, so a capability that fired last week and went
# quiet this week looked identical to a healthy one. switch_review covers exactly that silence but
# only for the gated switches in its SWITCH_CAPABILITY. Read-only apart from its own history file
# and its invocation heartbeat: ORCH_FIRING_MONITOR_DISABLED=1 stops the history write, and
# ORCH_DISABLE_STEPS skips the step, so nothing is written. The regression alarm needs at least two
# snapshots, so the first run only establishes a baseline.
if _cadence_due capability-firing-monitor && _attempt_ok capability-firing-monitor; then
  echo "  [cadence] capability firing monitor (weekly; regressions + overdue against declared cadence)"
  if python3 "$ORCH/capability_firing_monitor.py" --record --json \
       > "$STAMP_DIR/capability-firing-monitor.json" 2>> "$STAMP_DIR/capability-firing-monitor.log"; then
    _mark_success capability-firing-monitor
    # Each finding becomes one agent issue the opener starts; it closes when the monitor stops
    # reporting it (instrument_findings.py; ORCH_INSTRUMENT_FINDING_ISSUES=0 turns it off). Its own
    # failure never fails this step: the step's artifact is already written.
    python3 "$ORCH/instrument_findings.py" reconcile --instrument capability-firing-monitor \
      >> "$STAMP_DIR/instrument-findings.log" 2>&1 || echo "  [warn] instrument findings (firing) failed; see instrument-findings.log"
  else
    _mark_fail capability-firing-monitor "see $STAMP_DIR/capability-firing-monitor.log"
  fi
fi
# Does triggering a capability actually help, and should the front door recommend it more? The
# advisor recorded a `match` per candidate and nothing recorded what happened next, so "recommend the
# useful ones more often" had no signal. Pure read of the ledger.
#
# BOTH QUANTITIES ON EVERY RUN. A propensity report with no resolved outcomes looks identical to one
# built on evidence, which is how the pattern miner reported success for 43 days while accepting
# zero events. So the evidence count is echoed next to the experiment count, and a run with no
# evidence says PRIOR-ONLY rather than passing quietly.
if _cadence_due capability-propensity && _attempt_ok capability-propensity; then
  echo "  [cadence] capability propensity (usefulness-weighted recommendation)"
  if python3 "$ORCH/capability_propensity.py" report --json \
       > "$STAMP_DIR/capability-propensity.json" 2>> "$STAMP_DIR/capability-propensity.log"; then
    _prop_ev=$(python3 -c 'import json,sys;d=json.load(open(sys.argv[1]));print(d["capabilities_with_evidence"],d["capability_count"],d["experiment_count"],d["resolved_experiment_count"])' \
                 "$STAMP_DIR/capability-propensity.json" 2>/dev/null || echo "? ? ? ?")
    set -- $_prop_ev
    if [[ "${1:-0}" == "0" ]]; then
      echo "    PRIOR-ONLY: 0 of ${2:-?} capabilities have usefulness evidence; ${3:-?} experiments, ${4:-?} resolved — the loop is not learning yet"
    else
      echo "    evidence: ${1} of ${2} capabilities; ${3} experiments, ${4} resolved"
    fi
    # THE PROVENANCE MIX, never printed apart from the rate it qualifies. "11 of 12 useful" read as
    # a measurement of usefulness for as long as nothing said all 12 were self-assessed by the agent
    # that chose the capability, from one model under near-identical instructions.
    _prov=$(python3 -c 'import json,sys;d=json.load(open(sys.argv[1]));print(d.get("verdict_count",0),d.get("verdicts_outcome_derived",0),d.get("capabilities_with_multiple_judge_arms",0))'               "$STAMP_DIR/capability-propensity.json" 2>/dev/null || echo "? ? ?")
    set -- $_prov
    echo "    verdicts: ${1:-?} (${2:-?} outcome-derived, ${3:-?} capabilities with >1 judge arm) — a self-reported-only mix is an opinion mix, not a measurement"
    # THE THIRD ACTION. Promote and demote cannot say "worth having and BROKEN", so a capability
    # that should be fixed could only be silenced. REPORT-ONLY: nothing is applied and nothing is
    # queued for anyone. Both quantities, so "0 proposals" cannot read as patience: the drainable
    # count (repairs recorded) prints beside the blocking one.
    _rep=$(python3 -c 'import json,sys;d=json.load(open(sys.argv[1]));print(d.get("repair_proposal_count",0),d.get("repair_proposals_worth_having",0),d.get("repairs_recorded",0),d.get("find_count",0))'              "$STAMP_DIR/capability-propensity.json" 2>/dev/null || echo "? ? ? ?")
    set -- $_rep
    if [[ "${1:-0}" != "0" || "${4:-0}" != "0" ]]; then
      echo "    repair proposals: ${1} (${2} worth having and broken), repairs recorded ${3}; defect finds ${4} — report only, see $STAMP_DIR/capability-propensity.json"
    fi
    # DETECTION half of the same loop: which surfaces did a capability's work by hand while never
    # selecting it. REPORT-ONLY here on purpose -- `--apply` exists and is deliberately not passed,
    # the same way feature_scan is wired, because a promotion widens a bound set and widening the
    # narrowing mechanism without a diff anyone saw is how it quietly stops narrowing.
    python3 "$ORCH/capability_propensity.py" detect --json \
      > "$STAMP_DIR/capability-selection-detect.json" \
      2>> "$STAMP_DIR/capability-propensity.log" || true
    _det=$(python3 -c 'import json,sys;d=json.load(open(sys.argv[1]));print(len(d["promotions"]),len(d["demotions"]))' \
             "$STAMP_DIR/capability-selection-detect.json" 2>/dev/null || echo "? ?")
    set -- $_det
    if [[ "${1:-0}" != "0" || "${2:-0}" != "0" ]]; then
      echo "    selection gaps: ${1} promotion(s), ${2} demotion(s) proposed — see $STAMP_DIR/capability-selection-detect.json"
    fi
    _mark_success capability-propensity
  else
    _mark_fail capability-propensity "see $STAMP_DIR/capability-propensity.log"
  fi
fi
if _cadence_due feature-scan && _attempt_ok feature-scan; then
  # The missing caller for features.py (RULE OF THREE). Its registry held 20 entries, all already
  # `hardened`, so the capability looked idle when it was actually BLIND — nothing ever called it.
  # Measured 2026-08-20: 60 of 74 reusable modules in this tree had never been logged, including
  # four created the previous day. REPORT-ONLY: writing entries needs --apply, deliberately not
  # passed here, because bulk-logging production modules at `ad-hoc` would understate their maturity.
  # Owner decision 2026-12-10 (brief: Audits/Orchestrator/2026-12-10-not-acted-on.md section 5):
  # keep it report-only. The value chain stops at acted_on because nothing but the weekly report's
  # features.summary READS the registry; --apply alone would add writes no consumer acts on. Revisit
  # only with a consumer that consults the registry before building (e.g. the dedup preflight).
  # Owner decision 2026-12-10, "feed the dup check": that consumer now reads the SCAN, not --apply's
  # writes: `capability_admission.py --preflight` names matching unlogged structures to the builder
  # (`--scan-hits` counts the runs that found one). --apply stays held.
  echo "  [cadence] feature scan (reusable structures the registry has never seen)"
  if python3 "$ORCH/feature_scan.py" --json > "$STAMP_DIR/feature-scan.json" \
       2>> "$STAMP_DIR/feature-scan.log"; then
    _mark_success feature-scan
  else
    _mark_fail feature-scan "see $STAMP_DIR/feature-scan.log"
  fi
fi
if _cadence_due capability-activation-audit && _attempt_ok capability-activation-audit; then
  # Can each capability fire AT ALL? Read-only static+ledger analysis; snapshots the reachable
  # count so progress is measured rather than asserted. Its fleet label index keeps each repo's last
  # good `gh label list` for 7 days; a read that fails keeps those labels, is reported unread and is
  # retried by the next run (an hour at the soonest), so an outage no longer blinds it for a week (a
  # failed refresh used to be cached as an EMPTY index). It still defers with the gh preflight:
  # that costs one tick of a daily step and saves one failing read per fleet repo (120 s each).
  if _gh_deferred; then
    echo "  [cadence] capability activation audit SKIPPED — gh deferred by the preflight (stamp untouched; retry next tick)"
  else
    echo "  [cadence] capability activation audit (daily; can each capability fire?)"
    if python3 "$ORCH/capability_activation_audit.py" --snapshot --json \
         > "$STAMP_DIR/capability-activation.json" 2>> "$STAMP_DIR/capability-activation-audit.log"; then
      _mark_success capability-activation-audit
      # Each unreachable row's defect becomes one agent issue (see the firing monitor step above).
      python3 "$ORCH/instrument_findings.py" reconcile --instrument capability-activation-audit \
        >> "$STAMP_DIR/instrument-findings.log" 2>&1 || echo "  [warn] instrument findings (activation) failed; see instrument-findings.log"
    else
      _mark_fail capability-activation-audit "see $STAMP_DIR/capability-activation-audit.log"
    fi
  fi
fi
# ORCH-ANCHOR: route-weights-publication-gap. The daily read of how old the hosted route weights are.
# It is here, not in the export step, because the outage it watches for is that step crashing. It is
# its own step, not part of the activation audit's success branch: a failing audit must not stop it.
if _cadence_due route-weights-publication && _attempt_ok route-weights-publication; then
  if _gh_deferred; then
    echo "  [cadence] route weights publication SKIPPED — gh deferred by the preflight (stamp untouched; retry next tick)"
  elif python3 "$ORCH/route_weights_export.py" --publication-gap \
         > "$STAMP_DIR/route-weights-publication.json" 2>> "$STAMP_DIR/instrument-findings.log"; then
    _mark_success route-weights-publication
    echo "  [cadence] route weights publication (daily): $(cat "$STAMP_DIR/route-weights-publication.json")"
    python3 "$ORCH/instrument_findings.py" reconcile --instrument route-weights-publication \
      >> "$STAMP_DIR/instrument-findings.log" 2>&1 || echo "  [warn] instrument findings (publication) failed; see instrument-findings.log"
  else
    _mark_fail route-weights-publication "route weights publication age unread; see $STAMP_DIR/instrument-findings.log"
  fi
fi
# ORCH-ANCHOR: tick-capability-evidence ----------------------------------------------------------
# THE TICK NOW CONSULTS THE FRONT DOOR AND RECORDS WHETHER A CAPABILITY HELPED. 21 of the 43
# capabilities live on this tick and four of them are bound to the `tick` surface in
# `capability_advisor.SURFACE_BINDINGS`, yet nothing here had ever called `advise()` and nothing had
# ever recorded an `invocation`/`outcome` edge against an advisory `match`. That is why the
# capability-propensity step above prints PRIOR-ONLY every run: the loop had a measurement and no
# producer. This is the producer, and it accrues hourly with no further human attention.
#
# PLACED HERE, BELOW `ORCH-ANCHOR: heartbeat-export` AND BELOW ALL FOUR STEPS IT GRADES
# (switch-review, capability-firing-monitor, capability-propensity, capability-activation-audit), so
# a step that ran THIS tick is graded on THIS tick. A producer above the heartbeat export runs and
# records nothing; `capability_activation_audit.heartbeat_env_gate` plus
# `test_capabilities.test_no_tick_producer_runs_above_the_heartbeat_export` fail the suite if this
# ever moves up there.
#
# IT CANNOT MANUFACTURE EVIDENCE, which is the real risk at 24 runs/day x 4 capabilities = 96
# potential data points. Two independent bounds, both in `capability_propensity.tick_evidence`:
# the experiment id is scoped to the UTC day (so the ledger idempotency keys admit at most ONE
# verdict per capability per day however many ticks run), and a verdict additionally requires the
# graded capability's own cadence ARTIFACT to have been regenerated since the last evaluation. Those
# cadences are daily and 6-daily, so the graded ceiling is ~1.3 verdicts/day, not 96.
#
# IT CANNOT STALL THE TICK. Read-only apart from the ledger events it exists to write: no gh, no
# network, no subprocess, no dispatch. `tick_evidence_guarded` arms a SIGALRM budget over the one
# blocking wait in the path (the ledger flock) and turns any exception into a reported field, so the
# subcommand exits 0 on a handled failure and the `if` below covers the rest.
# Kill switch: ORCH_TICK_EVIDENCE_DISABLED=1 (module-side, works from any caller) or
# ORCH_DISABLE_STEPS=tick-capability-evidence (shell-side, the repo's one mechanism). Either alone
# makes the tick behave exactly as it did before this wiring existed.
if _step_disabled tick-capability-evidence; then :; else
  if python3 "$ORCH/capability_propensity.py" tick-evidence \
       --budget-seconds "${ORCH_TICK_EVIDENCE_BUDGET_S:-30}" \
       2>> "$STAMP_DIR/tick-capability-evidence.log"; then :; else
    echo "  warn: tick capability evidence failed (continuing; see $STAMP_DIR/tick-capability-evidence.log)"
  fi
fi   # end: _step_disabled tick-capability-evidence
# ORCH-ANCHOR: tick-phase-consult ----------------------------------------------------------------
# AND THE SAME THING FOR THE TICK'S PHASES. The step above consults the BARE `tick` surface, which
# binds four capabilities and grades them. Fourteen more are bound to the tick's PHASES
# (`tick:capacity`, `tick:dispatch`, `tick:experiments`, `tick:redirect`, `tick:learning` -- the
# names come from this script's own first line, "capacity -> discover -> plan -> dispatch", and from
# its `--- Learning cadence ---` / `[cadence] redirect ...` / `[cadence] experiment follow-up`
# blocks). The tick is sub-surfaced because 18 capabilities in ONE reasoning context is the measured
# 13.62% selection condition; each phase resolves to 6-8, inside the 10-20 safe zone.
#
# EXTENDS THE #37 PATTERN, adds no second mechanism: same `capability_advisor.advise()` call, same
# `match` heartbeat, same placement rule (BELOW `ORCH-ANCHOR: heartbeat-export`, so the heartbeat it
# writes is actually enabled -- `test_capabilities.test_no_tick_producer_runs_above_the_heartbeat_export`
# fails the suite if this moves up), same fail-open discipline.
#
# IT DOES NOT MULTIPLY VERDICTS. `capability_propensity.tick_evidence` is the only writer of
# usefulness verdicts and it reads `binding_for("tick")`, which sub-surfacing does not touch: its
# ceiling stays ~1.3/day. This step writes ONLY advisory `match` events, and `_record_matches` keys
# idempotency on a digest of the consult text, which is stable per (surface, UTC day) -- so the
# whole added volume is 34 events on the first tick of each day and zero on the other 23.
#
# IT CANNOT STALL THE TICK. Read-only apart from those events: no gh, no network, no subprocess, no
# dispatch. `consult_phases_guarded` arms a SIGALRM budget over the one blocking wait (the ledger
# flock), fails open PER PHASE so one broken phase cannot silence the others, and the CLI always
# exits 0. Kill switch: ORCH_DISABLE_STEPS=tick-phase-consult (registered in cadence_registry.py,
# so the switch is real rather than a no-op that WARNs).
# OPT-IN since 2026-09-15 (ORCH_TICK_PHASE_CONSULT=1). Measured 2026-09-04..15: 3,371 offers to the
# five tick phases in eleven days, 0 declines, 0 triggers — nobody answers a tick phase — and the
# consult exhausted its 30 s budget before the redirect phase on every tick. Every capability that
# was bound to a tick phase is also bound to a rail-exercise phase, so nothing loses its findability.
if [[ "${ORCH_TICK_PHASE_CONSULT:-0}" != "1" ]] || _step_disabled tick-phase-consult; then
  echo "  tick-phase consult: off by default (ORCH_TICK_PHASE_CONSULT=1 to re-enable)"
else
  if python3 "$ORCH/capability_advisor.py" --consult-tick-phases \
       2>> "$STAMP_DIR/tick-phase-consult.log"; then :; else
    echo "  warn: tick phase consult failed (continuing; see $STAMP_DIR/tick-phase-consult.log)"
  fi
fi   # end: tick-phase-consult
# RETIRED BY DEFAULT since 2026-09-15: the assessment exists for the dispatch lane's backlog and its
# label writes are gated (ORCH_ISSUE_AUTOREADY), so with both off it was 1,350 invocations in eleven
# days feeding nothing. The retirement is the `retired` field on this step's cadence_registry row;
# `_cadence_due` honours it and prints a `[retired]` line naming the flags that bring it back.
# Change the row, never this call site: a second copy of the condition here is what went silent.
if _cadence_due issue-readiness && _attempt_ok issue-readiness; then
  # Decide which open issues the fleet may work, WITHOUT routing that decision through the owner.
  # `backlog._is_ready` reads a label only a human ever applied, so the ready queue tracked one
  # person's spare time: 94 issues open, backlog at 1. This applies `status: ready` to actionable
  # non-risk issues and sends only risk-labelled ones to a non-blocking, auto-expiring question
  # (measured 2026-08-11: 32 auto / 5 owner -> 6.6 min/week against a 30 min/week budget).
  # Writes are gated on ORCH_ISSUE_AUTOREADY=1; without it this is a read-only assessment.
  if _gh_gate search && _gh_gate core; then
    echo "  [cadence] issue readiness (daily; auto-ready actionable non-risk issues)"
    readiness_json="$STAMP_DIR/issue-readiness.json"
    readiness_tmp="$readiness_json.tmp"
    readiness_args=(--json)
    [ "${ORCH_ISSUE_AUTOREADY:-}" = "1" ] && readiness_args+=(--apply)
    # Repair task-type labels first so classify() can route campaign work to the codemod lane
    # instead of implement. Measured 2026-08-19: the Trend_Model_Project legacy-removal issues
    # (#5852..#5858) carried ZERO labels, so 384 files of mechanical removal routed as `implement`.
    # Only fires where no routing signal already exists; never overrides one.
    if [ "${ORCH_ISSUE_AUTOREADY:-}" = "1" ]; then
      python3 "$ORCH/issue_readiness.py" --apply-task-labels --json \
        >> "$STAMP_DIR/issue-readiness.log" 2>&1 || true
    fi
    if python3 "$ORCH/issue_readiness.py" "${readiness_args[@]}" > "$readiness_tmp" \
         2>> "$STAMP_DIR/issue-readiness.log"; then
      mv "$readiness_tmp" "$readiness_json"
      _mark_success issue-readiness
    else
      rm -f "$readiness_tmp"
      _mark_fail issue-readiness "see $STAMP_DIR/issue-readiness.log"
    fi
  else echo "  [cadence] issue readiness SKIPPED — gh budget shed or gh deferred (stamp untouched; retry next tick)"; fi
fi
# The sweep is also due while its post-merge recheck has not run within the sweep's own period.
# `.last-durability-sweep` says a sweep exited 0; `.last-durability-recheck` (written only by
# durability_sweep.py, only when the recheck ran) says the recheck did. On 2026-12-13 nine hourly
# hand runs without ORCH_RUN_RUNTIME_AC=1 stamped the first, so the tick skipped the sweep and no
# merge was rechecked for two days. With ORCH_RUN_RUNTIME_AC paused, only the first stamp counts.
_durability_recheck_owed() {
  [[ "${ORCH_RUN_RUNTIME_AC:-}" == "1" ]] || return 1
  _due "$STAMP_DIR/.last-durability-recheck" "$(cadence_days durability-sweep)"
}
_durability_sweep_due() {
  _cadence_due durability-sweep && return 0
  _step_disabled durability-sweep && return 1
  _step_retired durability-sweep && return 1
  if _durability_recheck_owed; then
    echo "  [cadence] durability sweep due: its post-merge recheck has not run since $(
      date -u -r "$STAMP_DIR/.last-durability-recheck" +%FT%TZ 2>/dev/null || echo 'any record')"
    return 0
  fi
  return 1
}
if _durability_sweep_due && _attempt_ok durability-sweep; then
  if _gh_gate search; then
    echo "  [cadence] durability sweep (daily)"
    # Output goes to a LOG, never /dev/null: this step failed 71 times in a row (2026-08-21..09-14)
    # with its traceback discarded, so the ALERT named the step and nothing said why.
    if python3 "$ORCH/durability_sweep.py" >> "$STAMP_DIR/durability-sweep.log" 2>&1; then
      _mark_success durability-sweep
      # Research-document durability (owner decision 2026-12-13): a research arm's document is
      # durable when the issues it filed were closed by merged PRs this sweep just judged durable.
      # It reads the sweep's labels, so it runs only after a successful sweep. Its own failure
      # never touches the sweep's stamp. Kill switches: ORCH_DISABLE_STEPS=research-durability
      # (skip the step) or ORCH_RESEARCH_DURABILITY=0 (run read only).
      if ! _step_disabled research-durability; then
        python3 "$ORCH/research_subjects.py" judge-durability --apply \
          2>> "$STAMP_DIR/research-durability.log" | tee -a "$STAMP_DIR/research-durability.log" \
          | sed 's/^/  [cadence] /' || echo "  [cadence] research durability FAILED — see $STAMP_DIR/research-durability.log"
      fi
    else _mark_fail durability-sweep "see $STAMP_DIR/durability-sweep.log"; fi
  else echo "  [cadence] durability sweep SKIPPED — gh search budget shed or gh deferred (stamp untouched; retry next tick)"; fi
fi
# Review outcomes (P3 part B, every tick, local reads only). The closer's judge decisions live only in
# its ledger rows, which are dropped when a target completes, days before the sweep above judges the
# merge they were about. Copy each into the Brain (review_decisions), then grade `close` decisions by
# that merge's swept durability. Every tick because the ledger keeps only a row's latest judgement.
# Kill switch: ORCH_DISABLE_STEPS=review-outcomes. Rollback: review_outcomes.py restore.
if _step_disabled review-outcomes; then :; else
  python3 "$ORCH/review_outcomes.py" run 2>> "$STAMP_DIR/review-outcomes.log" \
    | tee -a "$STAMP_DIR/review-outcomes.log" | sed 's/^/  [cadence] /' || true
fi
# M2 live (#643): adjudicate the newest persisted disputes once, certified from the merged commit,
# shadow only. Daily, after the sweep above has written the truth the earlier advice is graded on.
if _cadence_due adjudicator-live && _attempt_ok adjudicator-live; then
  # The kill switch is read by the module (`--enabled`), so the shell and Python agree on what counts as off.
  if python3 "$ORCH/adjudicator_live.py" --enabled && _gh_gate search; then
    echo "  [cadence] adjudicator live shadow (daily; new disputes, certified, at most ${ORCH_ADJUDICATOR_LIVE_LIMIT:-3})"
    python3 "$ORCH/adjudicator_live.py" >> "$STAMP_DIR/adjudicator-live.log" 2>&1 && rc=0 || rc=$?
    if (( rc == 0 )); then
      _mark_success adjudicator-live
    elif (( rc == 75 )); then
      echo "  [cadence] adjudicator live busy — another pass holds the lock; stamp untouched, retry next tick"
    else
      _mark_fail adjudicator-live "see $STAMP_DIR/adjudicator-live.log"
    fi
  else echo "  [cadence] adjudicator live SKIPPED — switched off, gh budget shed or gh deferred (stamp untouched; retry next tick)"; fi
fi
# Refresh promotion readiness and active priors only after late outcomes and
# durability have landed. This consumes exact capability-version joins and is
# idempotent; target-specific rollback execution remains outside this step.
if _cadence_due capability-causal-reconcile && _attempt_ok capability-causal-reconcile; then
  echo "  [cadence] capability causal lifecycle reconciliation (daily)"
  if python3 "$ORCH/capability_lifecycle.py" reconcile-all >> "$STAMP_DIR/capability-lifecycle.log" 2>&1; then
    _mark_success capability-causal-reconcile
  else
    _mark_fail capability-causal-reconcile "see $STAMP_DIR/capability-lifecycle.log"
  fi
fi
# RETIRED 2026-07-08 (audit Gap C close-out): the daily LangSmith GH-ARTIFACT fetch+ingest step
# was removed. It failed on every run for months (the consumer-CI producer chain never writes the
# ndjson artifacts — "starved") and contributed ZERO cost rows, while three OTHER paths now feed
# the cost plane fully: langsmith_direct (API, below — the live source of all source='langsmith'
# rows), ccusage per-run attribution, and ledger_reconcile's native per-run cost/latency harvest
# (item 16j). Duplicative + always-failing → retired rather than fixed. The langsmith_fetch.py
# MODULE is kept: periodic_report.py still calls its artifact-HEALTH diagnostic (read-only), which
# is the honest place for "the producer chain is starved" to surface. Revive this step only if a
# consumer-CI artifact producer is ever actually landed.
# Direct LangSmith API pull — the path that ACTUALLY delivers cost/token data into the Brain. The
# GH-artifact chain above is starved (no consumer CI writes the ndjson; consumer runtime records carry
# no cost + no orchestrator-joinable ref). langsmith_direct shapes workflows-agents runs into
# langsmith-fleet/v1 and reuses langsmith_pull's github_pr/run_id join. Idempotent (costs PK=run_id);
# hits the LangSmith API (not gh) so no gh gate. Verified live 2026-06-19: 95 cost + 193 trace rows.
if _cadence_due langsmith-direct && _attempt_ok langsmith-direct; then
  if [[ -n "${LANGSMITH_API_KEY:-}" ]]; then
    echo "  [cadence] LangSmith direct cost/trace pull (daily; source=langsmith into the Brain)"
    # stdout is an allowlisted aggregate, never raw exceptions or trace payloads.
    # Suppress interpreter/argparse stderr too; the branch records even a startup failure.
    if python3 "$ORCH/langsmith_direct.py" --ingest --summary-only 2>/dev/null; then
      echo '  [cadence] langsmith-direct result=ok'
      _mark_success langsmith-direct
    else
      echo '  [cadence] langsmith-direct result=failed'
      _mark_fail langsmith-direct
    fi
  else echo "  [cadence] LangSmith direct pull SKIPPED — no LANGSMITH_API_KEY"; fi
fi
if _cadence_due ledger-reconcile && _attempt_ok ledger-reconcile; then
  echo "  [cadence] local ledger reconciliation (daily)"
  # Output to its own log (2026-11-27): 118 consecutive failures since 10-24 said nothing about WHY,
  # because stdout and stderr went to /dev/null; the fail hint now carries the log's last line.
  if python3 "$ORCH/ledger_reconcile.py" reconcile --strict >> "$STAMP_DIR/ledger-reconcile.log" 2>&1; then
    _mark_success ledger-reconcile
  else
    _mark_fail ledger-reconcile "$(tail -n 1 "$STAMP_DIR/ledger-reconcile.log" 2>/dev/null | cut -c1-200)"
  fi
fi
if _cadence_due ccusage-reconcile && _attempt_ok ccusage-reconcile; then
  echo "  [cadence] ccusage per-run attribution (daily)"
  if python3 "$ORCH/ccusage_reconcile.py" reconcile --strict >> "$STAMP_DIR/ccusage-reconcile.log" 2>&1; then
    _mark_success ccusage-reconcile
  else
    _mark_fail ccusage-reconcile "$(tail -n 1 "$STAMP_DIR/ccusage-reconcile.log" 2>/dev/null | cut -c1-200)"
  fi
fi
# Retired 2026-12-23 (runs only with ORCH_RANGE_LANE_ROLLOUT=1).
# The slot runs on its SITUATION as well as daily (2026-12-13): a range-typed record the opener judged
# startable and could not start (cap full) waits ~200 min, which a once-a-day run met by chance only;
# 143 days without an invocation. `--due` reads local files only, prints the blocking and drainable
# numbers every pass, and the module's own 24 h dispatch stamp (SLOT_DISPATCH_INTERVAL_S) bounds it.
range_trigger=""
if ! _step_disabled range-rollout && ! _step_retired range-rollout; then
  if [[ "$mode" == "active" && "${ORCH_RANGE_LANE_ROLLOUT:-0}" == "1" ]]; then
    range_due_line="$(python3 "$ORCH/range_lane_rollout.py" --due 2>>"$STAMP_DIR/range-rollout.log")" \
      && range_trigger="situation"
    echo "  [cadence] ${range_due_line:-range slot: due check printed nothing (see range-rollout.log)}"
  fi
  if [[ -z "$range_trigger" ]] && _cadence_due range-rollout; then
    range_trigger="daily"
  fi
fi
if [[ -n "$range_trigger" ]] && _attempt_ok range-rollout; then
  # item 14 (2026-07-08 audit): the five range lanes (testgen/epic/codemod/cross_repo/runtime_ac)
  # were built + selftested but NOTHING invoked them (audit F9: range built != flowing). Daily
  # slot, artifact at $STAMP_DIR/range-rollout.json. Population: the backlog plus opener-core's
  # range-typed records (2026-12-06). With ORCH_RANGE_LANE_ROLLOUT=1
  # this step actively dispatches (max 1/day) through the module's own triple guard; active ticks
  # only, so shadow runs and ORCH_RANGE_LANE_ROLLOUT=0 stay preview.
  echo "  [cadence] range-lane rollout (${range_trigger}; retired unless ORCH_RANGE_LANE_ROLLOUT=1)"
  if [[ "$range_trigger" == "situation" ]]; then
    range_args=(--opener-only --json --max-dispatches 1)
  else
    range_args=(--cached-backlog --json --max-dispatches 1)
  fi
  range_live=0
  if [[ "$mode" == "active" && "${ORCH_RANGE_LANE_ROLLOUT:-0}" == "1" ]]; then
    range_args+=(--apply --confirm-rollout)
    range_live=1
  fi
  # Pass the preflight deferral reason to the rollout so it can use it as the refresh failure
  # message when the cache is stale or unreadable
  if [[ -n "${gh_defer_reason:-}" ]]; then
    range_args+=(--gh-defer-reason "$gh_defer_reason")
  fi
  # The consumer of evidence acquisition's `routed` (written by that step earlier in this tick).
  range_args+=(--evidence-plan "$STAMP_DIR/evidence-acquisition-plan.json")
  if [[ "$range_live" == "1" ]] && _gh_deferred; then
    # Both live paths need GitHub to confirm target eligibility. Leave the daily stamp alone.
    echo "  [cadence] range-lane rollout SKIPPED — live dispatch, gh deferred by the preflight (stamp untouched; retry next tick)"
  elif [[ "$range_live" == "1" ]] && ! python3 "$ORCH/range_lane_rollout.py" --dispatch-window-open 2>>"$STAMP_DIR/range-rollout.log"; then
    echo "  [cadence] range-lane rollout SKIPPED — dispatch window closed or unreadable (stamp untouched; retry next tick)"
  elif python3 "$ORCH/range_lane_rollout.py" "${range_args[@]}" > "$STAMP_DIR/range-rollout.json" 2>>"$STAMP_DIR/range-rollout.log"; then
    _mark_success range-rollout
  else
    _mark_fail range-rollout "see $STAMP_DIR/range-rollout.log"
  fi
fi
if _cadence_due runtime-ac-flow && _attempt_ok runtime-ac-flow; then
  # Live firing and the denominator come from structured runtime_ac_gate events.
  # Legacy cron text is archival only and cannot attach a target to a spec path.
  echo "  [cadence] runtime-AC structured gate-flow monitor (daily; read-only)"
  if python3 "$ORCH/runtime_ac_flow_monitor.py" --json \
      --write-report "$STAMP_DIR/runtime-ac-flow-monitor.json" \
      > "$STAMP_DIR/runtime-ac-flow-monitor.log" 2>&1; then
    _mark_success runtime-ac-flow
  else
    _mark_fail runtime-ac-flow "see $STAMP_DIR/runtime-ac-flow-monitor.log"
  fi
fi
if _cadence_due offload-retention && _attempt_ok offload-retention; then
  # Isolated offload copies past retention, held by no live process (dispatcher.prune_offload_copies).
  echo "  [cadence] offload copy retention (hourly; deletes only under the offloads dir)"
  if python3 "$ORCH/dispatcher.py" prune-offloads --json \
      > "$STAMP_DIR/offload-retention.json" 2> "$STAMP_DIR/offload-retention.log"; then
    _mark_success offload-retention
    sed -n '/^offload retention/p' "$STAMP_DIR/offload-retention.log"
  else
    cat "$STAMP_DIR/offload-retention.log"
    _mark_fail offload-retention "see $STAMP_DIR/offload-retention.log"
  fi
fi
if _cadence_due agent-runtime-retention && _attempt_ok agent-runtime-retention; then
  # Agent runtime session/chat history past retention (dispatcher.prune_agent_runtime).
  echo "  [cadence] agent-runtime retention (hourly; deletes session/chat history older than retention)"
  if python3 "$ORCH/dispatcher.py" prune-agent-runtime --json \
      > "$STAMP_DIR/agent-runtime-retention.json" 2> "$STAMP_DIR/agent-runtime-retention.log"; then
    _mark_success agent-runtime-retention
    sed -n '/^agent-runtime retention/p' "$STAMP_DIR/agent-runtime-retention.log"
  else
    cat "$STAMP_DIR/agent-runtime-retention.log"
    _mark_fail agent-runtime-retention "see $STAMP_DIR/agent-runtime-retention.log"
  fi
fi
if _cadence_due replay-trial-retention && _attempt_ok replay-trial-retention; then
  # Replay trial virtual environments past retention (replay_trial.prune_replay_trial).
  echo "  [cadence] replay-trial retention (hourly; deletes old venvs, keeps results)"
  if python3 "$ORCH/replay_trial.py" prune --json \
      > "$STAMP_DIR/replay-trial-retention.json" 2> "$STAMP_DIR/replay-trial-retention.log"; then
    _mark_success replay-trial-retention
    sed -n '/^replay-trial retention/p' "$STAMP_DIR/replay-trial-retention.log"
  else
    cat "$STAMP_DIR/replay-trial-retention.log"
    _mark_fail replay-trial-retention "see $STAMP_DIR/replay-trial-retention.log"
  fi
fi
if _cadence_due playbook-remine && _attempt_ok playbook-remine; then
  # The mined playbook rules' drain (playbook_miner.remine): local reads only until the earliest
  # admitted rule nears its lapse, then one wall-bounded GitHub slice per tick. A partial read or a
  # budget wait is progress, not a failure; only a crash marks the step failed.
  echo "  [cadence] playbook re-mine check (hourly; reads GitHub only when due)"
  remine_args=(remine)
  _gh_deferred && remine_args+=(--no-fetch)
  if python3 "$ORCH/playbook_miner.py" "${remine_args[@]}" >> "$STAMP_DIR/playbook-remine.log" 2>&1; then
    _mark_success playbook-remine
    tail -n 1 "$STAMP_DIR/playbook-remine.log" | sed 's/^/  [cadence] /'
  else
    _mark_fail playbook-remine "see $STAMP_DIR/playbook-remine.log"
  fi
fi
if _cadence_due research-usage-guard && _attempt_ok research-usage-guard; then
  echo "  [cadence] research usage guard report (daily; local/no-LLM)"
  if python3 "$ORCH/research_usage_guard.py" report --fail-on-alert \
      --write-report "${ORCH_STATE_DIR:-$HOME/.codex/orchestrator}/research-usage-report.json" \
      > "$STAMP_DIR/research-usage-report.log" 2>&1; then
    _mark_success research-usage-guard
  else
    _mark_fail research-usage-guard "see $STAMP_DIR/research-usage-report.log"
  fi
fi
if _cadence_due relearn && _attempt_ok relearn; then
  echo "  [cadence] relearn + beliefs report (weekly)"
  if python3 "$ORCH/relearn_report.py" >/dev/null 2>&1; then _mark_success relearn; else _mark_fail relearn; fi
fi
# Observe once per tick, even during publication backoff or budget SKIPs. No network or publication.
python3 "$ORCH/route_weights_export.py" --record-capacity-tick --state-dir "$STAMP_DIR" \
  || echo "  warn: capacity publish observation unavailable; state changes remain held"
if _cadence_due route-weights-export && _attempt_ok route-weights-export; then
  # Hourly export, PUBLISHED ON CADENCE when the owner's switch is set. Until 2026-09-21 the hourly
  # path never passed --publish, so the export the fleet's delegation policy fetches from
  # exports/route-weights was the one-off of 2026-09-04 while relearn moved from version ~50 to 63:
  # a learner whose output nobody could receive. The owner asked for cadence publication on
  # 2026-09-21. The script still refuses to publish unless ORCH_ROUTE_WEIGHTS_PUBLISH=1 is in the
  # environment (~/.bash_profile for launchd) and pushes only when the remote artifact would change.
  if [[ "${ORCH_ROUTE_WEIGHTS_PUBLISH:-0}" == "1" ]]; then
    echo "  [cadence] route weights export (hourly; publishing to exports/route-weights when changed)"
  else
    echo "  [cadence] route weights export (hourly; shadow — ORCH_ROUTE_WEIGHTS_PUBLISH!=1, remote publish blocked)"
  fi
  route_weights_export_start=$(date -u +%s)
  echo "  [cadence] route weights export start $(date -u +%Y-%m-%dT%H:%M:%SZ) duration=0"
  if python3 "$ORCH/route_weights_export.py" --publish --state-dir "$STAMP_DIR" \
       > "$STAMP_DIR/route-weights-export.log" 2>&1; then
    _mark_success route-weights-export
    sed -n '/^\[cadence\] capacity publish held:/p' "$STAMP_DIR/route-weights-export.log"
  else
    cat "$STAMP_DIR/route-weights-export.log"
    _mark_fail route-weights-export "see $STAMP_DIR/route-weights-export.log"
  fi
  echo "  [cadence] route weights export end $(date -u +%Y-%m-%dT%H:%M:%SZ) duration=$(( $(date -u +%s) - route_weights_export_start ))"
fi
if _cadence_due periodic-report && _attempt_ok periodic-report; then
  echo "  [cadence] periodic dataset report + observability dashboard (weekly)"
  if python3 "$ORCH/periodic_report.py" --json > "$STAMP_DIR/periodic-report.json" && \
     python3 "$ORCH/observability_dashboard.py" --write-markdown "$STAMP_DIR/observability-dashboard.md" --json > "$STAMP_DIR/observability-dashboard.json"; then
    _mark_success periodic-report
  else _mark_fail periodic-report; fi
fi
# Stage 2 of the DEFERRED keepalive-supervisor path (IMPROVEMENT_BACKLOG.md "Future development"):
# for each OPEN keepalive PR, record keepalive's blunt action vs redirect_policy's shadow
# recommendation vs the eventual outcome -> builds the A/B corpus that would EARN a live supervisor.
# SHADOW-ONLY: keepalive_shadow.py takes NO action on any PR (no second controller -> no split-brain).
# Safe in both modes (records only to the LOCAL corpus). Daily, fail-open, capped.
if _cadence_due keepalive-shadow && _attempt_ok keepalive-shadow; then
  if _gh_gate search; then
    echo "  [cadence] keepalive shadow corpus (daily; shadow-only, no live action)"
    # The PR list goes through a FILE, never a here-string. bash 5.3 pipes a here-string exactly as
    # it pipes a here-document: the shell writes the whole list into a pipe that only it will read,
    # before the loop starts. At about 34 bytes a line, more than fifteen open PRs overflow the 512
    # bytes a starved pipe gets. The loop's python3 reads /dev/null, so it cannot consume the list
    # it runs inside.
    keepalive_shadow_prs="$STAMP_DIR/keepalive-shadow-prs.txt"
    if gh search prs --owner stranske --label "agents:keepalive" --state open \
         --json repository,number --jq '.[] | "\(.repository.nameWithOwner)#\(.number)"' \
         > "$keepalive_shadow_prs" 2>/dev/null; then
      n=0
      while IFS= read -r pr; do
        [[ -z "$pr" ]] && continue
        python3 "$ORCH/keepalive_shadow.py" --shadow "$pr" < /dev/null >/dev/null 2>&1 || echo "    warn: shadow $pr failed (continuing)"
        n=$((n+1)); [[ "$n" -ge 25 ]] && break
      done < "$keepalive_shadow_prs"
      echo "    shadowed $n keepalive PR(s)"
      _mark_success keepalive-shadow
    else
      _mark_fail keepalive-shadow "gh PR search failed"
    fi
  else echo "  [cadence] keepalive shadow SKIPPED — gh search budget shed or gh deferred (stamp untouched; retry next tick)"; fi
fi
# Weekly: backfill the corpus with RESOLVED closed keepalive PRs (7-14 days old -> past the
# durability grace, so merged ones resolve to durable/reverted, not 'merged_pending'). Idempotent
# (dedups already-seeded targets), durability-labeled, fail-open. Complements the daily open-PR
# shadow above so the corpus captures terminal outcomes the open-PR pass never sees.
if _cadence_due keepalive-backfill && _attempt_ok keepalive-backfill; then
  if _gh_gate search; then
    echo "  [cadence] keepalive shadow backfill (weekly; resolved closed PRs + durability)"
    if python3 "$ORCH/keepalive_shadow.py" --backfill --days 14 --limit 40 >/dev/null 2>&1; then _mark_success keepalive-backfill; else _mark_fail keepalive-backfill; fi
  else echo "  [cadence] keepalive backfill SKIPPED — gh search budget shed or gh deferred (stamp untouched; retry next tick)"; fi
fi

# ORCH-ANCHOR: completion-ping -------------------------------------------------------------------
# EXTERNAL DEAD-MAN'S SWITCH, pinged on COMPLETION only. Every staleness monitor in this file
# (capability-firing-monitor, switch-review, tick-evidence) runs INSIDE the tick, so a tick that
# hangs, ABORTs in its preflight, or never starts reports nothing. 2026-09-26T04:40Z..10-02T01:35Z
# the tick sat in a here-doc for 5d20h, launchd skipped every hourly firing behind it, and not one
# line was printed. healthchecks.io is outside the machine and alerts when the pings STOP; the
# suggested check is period 1h, grace 2h (a catch-up tick ran 1h17m and skipped one firing).
#   * LAST, after every step: a ping from the top of the tick would keep arriving from a tick that
#     hangs halfway through, which is exactly the failure it exists to catch.
#   * --active only: a hand-run shadow tick must not mask a dead launchd job.
#   * It can never fail the tick. A missing hc-ping.sh, an unset HC_ORCHESTRATOR_URL or no network
#     all read as silence, and silence is the alarm. Off switch: unset HC_ORCHESTRATOR_URL in
#     ~/.codex/handoff/healthchecks.env (hc-ping.sh is then a no-op), or pause the check. A second
#     instance on the same machine points ORCH_HC_PING elsewhere so it cannot mask this one.
# Pinned by tests/test_tick_completion_ping.py, which also runs this block.
if [[ "$mode" == "active" ]]; then
  "${ORCH_HC_PING:-$HOME/.codex/bin/hc-ping.sh}" orchestrator 2>/dev/null || true
fi
