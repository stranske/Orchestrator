#!/usr/bin/env bash
# Decide whether main's head needs ONE re-verify, and dispatch it. The ONE decision for both
# callers, so the two can never disagree about when a red head is re-run:
#
#   * .github/workflows/ci-reverify.yml, on a ci.yml run COMPLETING on main (workflow_run). That
#     event fires for push runs only: GitHub raises no workflow_run for a run that GITHUB_TOKEN
#     dispatched (measured 2026-12-12: reconcile commit 3a69bbbc, dispatched run 48924120182, no
#     re-verify run followed).
#   * ci.yml's last job, `reverify-dispatched`, inside every dispatched run on main: the reconcile
#     commit's run (the 12-11 15.1 h case) and the re-verify runs themselves. It passes its own run
#     id, because its run is still in progress when it asks.
#
# Trigger: a run's red result, never a clock (owner, 2026-12-11).
#
# Inputs (env): RUN_SHA, RUN_CONCLUSION ("success" or anything else), GITHUB_REPOSITORY, GH_TOKEN;
# SELF_RUN_ID optional: that run is left out of the listed runs and counted by RUN_CONCLUSION.
#
# Rules, in order: a green run does nothing; a commit that is no longer main's head is left to its
# successor; a green run on the head, or one in flight (only runs on main count), does nothing (each
# completion decides again); two red runs mean the red repeats and is reported, never re-run;
# otherwise dispatch ci.yml with reverify=true once. An unreadable head or run list fails loudly,
# never dispatches blind; a refused dispatch fails. Every outcome prints its blocking and drainable
# counts.
set -uo pipefail

short="${RUN_SHA:0:8}"
if [ "$RUN_CONCLUSION" = "success" ]; then
  echo "$short: ci.yml run succeeded; blocking 0, drainable 0 — nothing to re-verify."
  exit 0
fi
if ! head="$(gh api "repos/$GITHUB_REPOSITORY/commits/main" --jq .sha)" || [ -z "$head" ]; then
  echo "::error::cannot read main's head; not re-verifying blind (the red run on $short stands)."
  exit 1
fi
if [ "$head" != "$RUN_SHA" ]; then
  head_short="${head:0:8}"
  if ! meta="$(gh api "repos/$GITHUB_REPOSITORY/commits/$head" --jq '{msg: .commit.message, parent: .parents[0].sha}')" \
      || [ -z "$meta" ]; then
    echo "::error::cannot read commit $head_short; not dispatching blind."
    exit 1
  fi
  msg="$(jq -r '.msg' <<<"$meta")"
  parent="$(jq -r '.parent' <<<"$meta")"
  if [ "${msg#chore(floor)}" != "$msg" ] && [ "$parent" = "$RUN_SHA" ]; then
    if ! head_runs="$(gh api "repos/$GITHUB_REPOSITORY/actions/workflows/ci.yml/runs?head_sha=$head&per_page=100" \
          --jq '[.workflow_runs[] | {id, status, conclusion}]')"; then
      echo "::error::cannot read ci.yml runs for $head_short; not dispatching blind."
      exit 1
    fi
    if [ "$(jq 'length' <<<"$head_runs")" -eq 0 ]; then
      echo "$head_short is a floor commit on $short with no ci.yml run; blocking 1, drainable 1 — dispatching ci.yml on main."
      gh workflow run ci.yml --repo "$GITHUB_REPOSITORY" --ref main
      exit 0
    fi
  fi
  echo "$short is no longer main's head ($head_short); that commit's own run judges it. blocking 0 for $short."
  exit 0
fi
if ! runs="$(gh api "repos/$GITHUB_REPOSITORY/actions/workflows/ci.yml/runs?head_sha=$RUN_SHA&branch=main&per_page=100" \
      --jq '[.workflow_runs[] | {id, status, conclusion}]')"; then
  echo "::error::cannot read ci.yml runs for $short; not re-verifying blind."
  exit 1
fi
self="${SELF_RUN_ID:-}"
others="$(jq --arg self "$self" '[.[] | select(($self == "") or ((.id | tostring) != $self))]' <<<"$runs")" || {
  echo "::error::cannot parse ci.yml runs for $short; not re-verifying blind."
  exit 1
}
green="$(jq '[.[] | select(.status == "completed" and .conclusion == "success")] | length' <<<"$others")"
flight="$(jq '[.[] | select(.status != "completed")] | length' <<<"$others")"
red="$(jq '[.[] | select(.status == "completed" and .conclusion != "success")] | length' <<<"$others")"
# The calling run is not yet complete in the listing; it is red (the success case left above).
if [ -n "$self" ]; then red=$((red + 1)); fi
if [ "$green" -gt 0 ]; then
  echo "$short already has $green green run(s); blocking 0, drainable 0."
  exit 0
fi
if [ "$flight" -gt 0 ]; then
  echo "$short has $flight run(s) in flight; their completion decides again. blocking 1, drainable 1 (pending)."
  exit 0
fi
if [ "$red" -ge 2 ]; then
  echo "::warning::$short is red on $red runs, re-verify included: the red repeats and needs a fix, not another run. blocking 1, drainable 0."
  exit 0
fi
echo "$short is main's head with $red red run(s) and no green one; blocking 1, drainable 1 — re-verifying."
gh workflow run ci.yml --repo "$GITHUB_REPOSITORY" --ref main -f reverify=true
