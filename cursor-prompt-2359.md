## Keepalive Next Task

Your objective is to satisfy the **Acceptance Criteria** by completing each **Task** within the defined **Scope**.

**This round you MUST:**
1. Implement actual code or test changes that advance at least one incomplete task toward acceptance.
2. Commit meaningful source code (.py, .yml, .js, etc.)—not just status/docs updates.
3. Mark a task checkbox complete ONLY after verifying the implementation works.
4. Focus on the FIRST unchecked task unless blocked, then move to the next.

**Guidelines:**
- Do not create branches or pull requests; commit only to the checked-out PR branch.
- Keep edits scoped to the current task rather than reshaping the entire PR.
- Use repository instructions, conventions, and tests to validate work.
- Prefer small, reviewable commits; leave clear notes when follow-up is required.
- Do NOT work on unrelated improvements until all PR tasks are complete.

## Pre-Commit Formatting Gate (Black)

Before you commit or push any Python (`.py`) changes, you MUST:
1. Run Black to format the relevant files (line length 100).
2. Verify formatting passes CI by running:
   `black --check --line-length 100 --exclude '(\.workflows-lib|node_modules)' .`
3. If the check fails, do NOT commit/push; format again until it passes.

## Before Every Push: Run This Repo's Own Checks

1. Run the lint, format and type checks this repository's CI runs (read `.github/workflows/` or the
   Makefile for the exact commands, for example ruff, black or mypy) on the files you changed, and run
   the Acceptance Criteria's named test(s).
2. Fix what fails before you push. Do not push a commit you know is red. If a failure is outside your
   change, say so in the PR body instead of working around it.

## Keep The Delivery To Code And Tests

- Do NOT add verification, evidence or acceptance documents (`docs/evidence/`, `docs/verification/`,
  `docs/acceptance/`) or tests that assert on a source file's bytes, unless a Task names that file.
- Record the test commands you ran and the deliberate-break result in the PR body or a PR comment.

**COVERAGE TASKS - SPECIAL RULES:**
If a task mentions "coverage" or a percentage target (e.g., "≥95%", "to 95%"), you MUST:
1. After adding tests, run TARGETED coverage verification to avoid timeouts:
   - For a specific script like `scripts/foo.py`, run:
     `pytest tests/scripts/test_foo.py --cov=scripts/foo --cov-report=term-missing -m "not slow"`
   - If no matching test file exists, run:
     `pytest tests/ --cov=scripts/foo --cov-report=term-missing -m "not slow" -x`
2. Find the specific script in the coverage output table
3. Verify the `Cover` column shows the target percentage or higher
4. Only mark the task complete if the actual coverage meets the target
5. If coverage is below target, add more tests until it meets the target

IMPORTANT: Always use `-m "not slow"` to skip slow integration tests that may timeout.
IMPORTANT: Use targeted `--cov=scripts/specific_module` instead of `--cov=scripts` for faster feedback.

A coverage task is NOT complete just because you added tests. It is complete ONLY when the coverage command output confirms the target is met.

**The Tasks and Acceptance Criteria are provided in the appendix below.** Work through them in order.

## Tasks
- [x] Add a default-off parameter to `refute_prompt()` (`src/adversarial.py:328`). When enabled, keep `"finding"` for the most serious problem and add `"others"` with up to four code-confirmed `{"severity": ..., "finding": ...}` entries with file:line, or an empty list. When disabled, preserve the prompt character for character.
- [x] Add the same default-off parameter to `review()` (`src/adversarial.py:544`) and honor it only for `codex`. Enable it for the first reading in `review_at_head()` (`src/adversarial.py:1457`); leave it off in `_run_second_reader()` (`src/adversarial.py:958`) and `judge_second_reader_finding()` (`src/adversarial.py:1049`).
- [x] Update `by_reviewer` storage (`src/adversarial.py:613`) to retain up to four `others` entries, skipping entries without finding text or with unknown severity. Preserve existing behavior for missing or non-list `others`.
- [x] Update the comments in `_coverage_floor()` (`src/adversarial.py:374`) and `review()` to say a reviewer settles one problem but may name more. Leave `aggregate_veto()` (`src/adversarial.py:389`) unchanged: verdict, vetoes, and `blockers` depend on `"finding"` alone.
- [x] Update `followup_body()` (`src/adversarial.py:1830`) to select the highest-severity `others` entry at medium or above, taking the first on ties. For blocked or passed first-reader issues, show it under `### Further finding of the same reading` within `## Why`, report the number omitted, and add a task and acceptance checkbox requiring a repair with a test that fails before the fix or evidence that it is not a defect. Leave second-reader issues and issues without an eligible entry unchanged.
- [x] Update the `## Scope` sentence in `followup_body()` (`src/adversarial.py:1830`) to cover both findings when present.

#### Acceptance criteria
- [x] `tests/test_adversarial_review_at_head.py::test_further_findings_are_kept_and_do_not_change_the_verdict` passes: a low main finding and a high entry in `others` yield PASS, no blockers, and the stored list.
- [x] `tests/test_adversarial_review_at_head.py::test_an_answer_without_others_is_read_as_before` passes for missing `others`, a string, and a list with an empty entry.
- [x] `tests/test_adversarial_review_at_head.py::test_the_issue_lists_at_most_two_findings` passes: of one low and three medium additional findings, exactly one medium appears, the omitted count is three, and the body passes the format check used by `test_the_format_check_accepts_the_text_as_filed`.
- [x] `tests/test_adversarial_review_at_head.py::test_only_the_first_codex_reading_asks_for_others` passes: only Codex’s first reading gets the longer prompt; Gemini, Claude, and all second readers get the original prompt.
- [x] `test_further_findings_are_kept_and_do_not_change_the_verdict` fails when `others` is deliberately dropped from storage and passes after storage is restored.

 

 

 Full Issue Text 



## Why
The after-merge review loses all but one finding before storage: `refute_prompt()` asks for “the single most serious problem” (`src/adversarial.py:337`), and `_first_json()` keeps one object (`src/adversarial.py:342`).

In nine prepared changes (not production), five with a planted fault, Codex named 4 of 5 faults in each of two single-finding runs and 5 of 5 with “up to five.” A second model judged 9 and 8 findings true in the single-finding runs (9 at most), versus 26 of 30 with “up to five”; wrong findings were 0 and 1 versus 4. In the three days to 31 December, Codex supplied 87 of 118 stored first readings, Gemini 29, and Claude 2. Gemini was not tested with the longer prompt.

The first reading of #2168 confirmed that all 10 repaired findings were gone (6 confirmations were needed), using a model family other than the one that wrote the repairs. The repair lanes cannot handle all true findings.

## Scope
Store additional findings from Codex’s first after-merge reading and surface at most one additional finding per follow-up issue.

## Non-Goals
Do not block merges or start more reviews (#2170). Do not change the daily limit, brake, or filing eligibility in `src/pass_followups.py`; a passing review with only medium-or-higher findings in `others` still files nothing. Do not use the built-in review commands from Codex or Claude Code. No scaffolding or TODO-only changes.

## Tasks
- [x] Add a default-off parameter to `refute_prompt()` (`src/adversarial.py:328`). When enabled, keep `"finding"` for the most serious problem and add `"others"` with up to four code-confirmed `{"severity": ..., "finding": ...}` entries with file:line, or an empty list. When disabled, preserve the prompt character for character.
- [x] Add the same default-off parameter to `review()` (`src/adversarial.py:544`) and honor it only for `codex`. Enable it for the first reading in `review_at_head()` (`src/adversarial.py:1457`); leave it off in `_run_second_reader()` (`src/adversarial.py:958`) and `judge_second_reader_finding()` (`src/adversarial.py:1049`).
- [x] Update `by_reviewer` storage (`src/adversarial.py:613`) to retain up to four `others` entries, skipping entries without finding text or with unknown severity. Preserve existing behavior for missing or non-list `others`.
- [x] Update the comments in `_coverage_floor()` (`src/adversarial.py:374`) and `review()` to say a reviewer settles one problem but may name more. Leave `aggregate_veto()` (`src/adversarial.py:389`) unchanged: verdict, vetoes, and `blockers` depend on `"finding"` alone.
- [x] Update `followup_body()` (`src/adversarial.py:1830`) to select the highest-severity `others` entry at medium or above, taking the first on ties. For blocked or passed first-reader issues, show it under `### Further finding of the same reading` within `## Why`, report the number omitted, and add a task and acceptance checkbox requiring a repair with a test that fails before the fix or evidence that it is not a defect. Leave second-reader issues and issues without an eligible entry unchanged.
- [x] Update the `## Scope` sentence in `followup_body()` (`src/adversarial.py:1830`) to cover both findings when present.

## Acceptance Criteria
- [x] `tests/test_adversarial_review_at_head.py::test_further_findings_are_kept_and_do_not_change_the_verdict` passes: a low main finding and a high entry in `others` yield PASS, no blockers, and the stored list.
- [x] `tests/test_adversarial_review_at_head.py::test_an_answer_without_others_is_read_as_before` passes for missing `others`, a string, and a list with an empty entry.
- [x] `tests/test_adversarial_review_at_head.py::test_the_issue_lists_at_most_two_findings` passes: of one low and three medium additional findings, exactly one medium appears, the omitted count is three, and the body passes the format check used by `test_the_format_check_accepts_the_text_as_filed`.
- [x] `tests/test_adversarial_review_at_head.py::test_only_the_first_codex_reading_asks_for_others` passes: only Codex’s first reading gets the longer prompt; Gemini, Claude, and all second readers get the original prompt.
- [x] `test_further_findings_are_kept_and_do_not_change_the_verdict` fails when `others` is deliberately dropped from storage and passes after storage is restored.
