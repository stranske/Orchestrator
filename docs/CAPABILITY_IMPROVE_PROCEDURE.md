# Asking and carrying out a `capability-improve:*` owner question

The weekly switch review (`capability_improvement.py`) raises at most 2 owner questions a week with
target `capability-improve:<capability>[@<hook>]`, for a capability that is not succeeding on
preliminary evidence. Each defaults to "keep collecting; no change" and ratifies at its 7-day expiry.

The session-start owner-question surface (`feedback.py questions --session-start`) lists these first
to an attended Claude Code session, and points here. Until 2026-12-15 this procedure was the prompt of
the weekly scheduled task `capability-improvement-conversation`. That task ran unattended, where
nobody can answer, and recorded 0 answers in its 2 runs. It is paused, not deleted.

Follow `~/.claude/CLAUDE.md` ("Decision requests", "Value-chain gate", "Holds") and this repo's
`CLAUDE.md` (§6 concept-first, merges only through `merge_guard`/merge-loop, the mirror-sync rules).

## 1. One brief per item, verified against code and live data

Do not copy the brief from the question text.

- **Value chain.** Quote the capability's line verbatim from `$ORCH_STATE_DIR/switch-review.md`
  (default `~/.codex/orchestrator/switch-review.md`, section "Capability value chain"). For a
  lane-hook item (`<cap>@<hook>`), quote its line from "Lane decision-point hooks" and run
  `python3 lane_hooks.py review --dry-run` in the mirror. Name the class of evidence for each number:
  production use in its own situation, trial, or fixture.
- **What it does and the outcome it exists for.** Read its ledger row
  (`python3 capabilities.py summary | python3 -c 'import json, sys; print(json.dumps(json.load(sys.stdin)["capabilities"][sys.argv[1]], indent=2))' <id>`)
  and its module. Read code from `origin/main` of the
  source clone (`git -C ~/.codex/orchestrator-src show origin/main:<path>`). Never edit that checkout.
- **What it depends on, and what depends on it.**
- **The first broken step and why**: wiring, the item itself, no demand, or design. Trace downstream,
  as §6 requires.
- **Two or three options.** Each names the change, the files, the measure that would show it worked,
  and whether it can be undone. Always include "keep collecting" (the default). Include "retire or
  unbind" where it is an honest option.
- **A recommendation with its reason.** "Keep and repair" alone is not one: name the broken step, the
  change and the measure. Before recommending retire or unbind, answer §6 line 6 in writing: was the
  evaluation itself deficient?

State the facts shared by all items once, above the items.

## 2. Ask

Put the briefs in the response text. Then ask with `AskUserQuestion`, one question per item, in the
same call as the surface's other items. The recommended option goes first, labelled "(Recommended)".
Each option's description says what choosing it changes. Never use a widget, a table to reply to, or
a file.

## 3. Record

`python3 ~/.codex/orchestrator-mirror/feedback.py answer <question_id> "<answer>"`. A skipped item is
`questions defer <question_id>`: the default stands. Nothing waits on an unanswered item.

## 4. Carry out every decision in the same session

- **Improve.** Make the change as a PR in stranske/Orchestrator, from a fresh worktree cut from
  `origin/main`. The PR body carries the six value-chain-gate build lines and the pass number. Run the
  touched tests, push, wait for CI, and merge only with
  `env -u ORCH_STATE_DIR -u ORCH_LOCAL_RUNTIME -u ORCH_CAPABILITIES_PATH -u ORCH_FEEDBACK_DB python3 ~/.codex/bin/merge-loop.py stranske/Orchestrator <N>`
  (never `gh pr merge`). Then run `~/.codex/bin/orch-mirror-sync.sh` once main's CI is green. If the
  change is bigger than one session, file it as an AGENT_ISSUE_FORMAT issue with a `priority:*` label.
- **Retire or unbind.** `capabilities.py transition --name <id> --to retired --reason "..." --evidence-ref "<PR or issue>"`, or a
  binding-removal PR, citing the value-chain line.
- **Keep collecting.** Nothing to do. The check asks again only once the evidence has doubled.

The owner's code review is never a step.
