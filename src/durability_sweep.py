#!/usr/bin/env python3
"""durability_sweep.py - resolve pending durability labels for merged orchestrator outcomes.

A merge is only a provisional success, and a provisional success still SCORES:
`feedback._is_success('pending', 'PASS')` is True, so every merged row this sweep leaves pending
counts as a win until it is judged. Days after the merge, the sweep finds THE merge each pending
row recorded (`find_merge`) and judges whether it held: durable, reverted, reopened, abandoned
(delivered nothing) or broke_later. broke_later needs a later fix PR that STATES it repairs the
merge (`reference_relation`; a bare `#N` names a sibling as often as a repair, and one that names it
without saying how closes it unjudgeable). It is read from EVERY fix PR merged since the merge,
one read per repo (`read_fix_window`); a merge that read did not reach is never durable, it waits
(`DRAIN_FIX_SEARCH`) and is closed unchecked if no run reaches it in time. A row whose merge cannot
be identified as the run's own is closed as `unjudgeable` and excluded from learning: never left
pending, never called a failure. So is a row GitHub never answers about: the merge lookup, the
revert check and the fix-PR read are asked again by every run, for RETRY_HORIZON_DAYS from the
first run that went unanswered.
Every row it does leave pending names what will judge it (`DRAINS`), and every run prints how many
rows are pending, how many of them something will drain, and how many nothing will.

`--selftest` runs fully offline against a temp feedback store.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import errno as _errno
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import adversarial
import feedback
import outcomes
import provision
import stated_repair_reader
import verifier_evidence

GRACE_DAYS = 7
REVERT_WINDOW_DAYS = (
    21  # reverts land within days of a merge; bound the base-commit scan to this window
)
SECONDS_PER_DAY = 86400
MAX_REVERT_PRS = 50
# THE FIX-PR READ (broke_later): one search per repo per run, bounded by merge date, read WHOLE.
# Until 2026-10-04 it was one unbounded `--limit 200`, and GitHub orders an unsorted search by
# relevance, so a repo with more fix PRs than that (Workflows 1,185 all-time, Trend_Model_Project
# 538) got 200 drawn from its whole history, and a merge's own weeks were read only by chance:
# 436 rows were judged durable that way. GitHub returns at most this many results to one query.
FIX_SEARCH_CAP = 1000
# A window holding FIX_SEARCH_CAP or more is split by merge date and its halves read newest first.
# The budget bounds a split that cannot converge, so it can never become a search per PR.
FIX_SEARCH_MAX_READS = 8
# Narrower than this a window is not split again: FIX_SEARCH_CAP fix PRs merged inside one minute
# is not a busy repository, it is a query GitHub did not apply.
FIX_SEARCH_MIN_SPLIT_S = 60
# The title words that make a merged PR a candidate repair. "fix" alone missed repairs titled
# otherwise (2026-12-13 probe, 91 days, 7 repos: #478 "repair diagram ... after comparison" repaired
# #457; LMS #734 and #854 "restore" a gate). The words are ONE OR group in the same search, so the
# read costs no extra call: `(fix in:title OR repair in:title ...)` returned exactly the union of the
# per-word searches on Orchestrator (425) and Workflows (146) that day. `in:title` must sit on EVERY
# word: `(fix OR repair) in:title` matched 1,000+ through bodies, because `gh pr list` wraps the
# query in parentheses. Not "follow-up" (its one candidate continued the work, it repaired nothing)
# or "harden" (no hits). A title word only admits a candidate: the stated-repair and same-issue rules
# below still decide whether it repairs the merge.
REPAIR_TITLE_WORDS = ("fix", "repair", "restore", "regression", "correct")


def _repair_title_terms() -> str:
    """The title half of the fix-PR search: every repair word, each carrying its own `in:title`."""
    return "(" + " OR ".join(f"{word} in:title" for word in REPAIR_TITLE_WORDS) + ")"


# A SAME-ISSUE REPAIR (2026-12-12, owner decision "Fix and re-score here"). A repair PR often never
# names the merge it repairs: it closes the SAME issue a few hours later (#478 repaired #457 through
# issue #417, #477 repaired #474 through #423, #483 repaired #473 through #425), so the stated-repair
# read alone left such merges durable, the label the learner trains as a success. A later fix PR
# counts as this merge's repair when it closes an issue this merge closed, merged within this window,
# and changes lines this merge wrote (adjudicator_live.repair_touches_reviewed_lines, local git). On
# the 521-merge dispute pool: 63 merges had such a closer; the fix-title filter is what keeps the
# multi-part siblings and bootstrap PRs out (4 "Codex bootstrap" PRs and 3 docs/perf PRs linked
# without it). A line check that cannot run is unknown, never durable.
SAME_ISSUE_REPAIR_WINDOW_S = 30 * 86400
# THE SAME-ISSUE BACKFILL (2026-12-12, owner: "close the second gap"). The rule above judges merges
# from its deploy on; a row the sweep had already recorded `durable` is never judged again, so the
# repairs that showed the defect (#457 repaired by #478, #474 by #477, #473 by #483) stayed durable.
# Every `durable` row checked before the rule's first deploy is read once more under it, up to
# SAME_ISSUE_BACKFILL_PER_RUN a run, newest first; a row read leaves the population by carrying
# SAME_ISSUE_REREAD in its notes, or by a new verdict. The sweep prints what remains.
SAME_ISSUE_RULE_FROM_TS = int(
    _dt.datetime(2026, 12, 12, 20, 45, 23, tzinfo=_dt.timezone.utc).timestamp()
)
SAME_ISSUE_BACKFILL_PER_RUN = 300
SAME_ISSUE_REREAD = "same-issue rule re-read"
SAME_ISSUE_RECHECK_SWITCH = "ORCH_DURABILITY_SAME_ISSUE_RECHECK"
# The phrase every same-issue repair note carries; the backfill relabels only on it.
SAME_ISSUE_NOTE = "closes the same issue"
# A later PR on the same issue is a REPAIR only if it was opened after this change merged (one
# opened before is a parallel attempt at the issue) and the issue is not an epic delivered in
# steps. Hand-checked on the first 5 live relabels (2026-12-13): 2 real; Workflows #3843 -> #3841
# was a parallel PR opened 6 min after it, and Orchestrator #509 -> #511, #512 -> #516 were steps
# of epic #428, which 7 PRs close. The known repairs' issues have 2 or 3 closing PRs.
SAME_ISSUE_MAX_CLOSING_PRS = 3
# THE ADVERSARIAL REVIEW FOLLOW-UP (2026-12-24, #2012). A BLOCKED panel files ONE follow-up issue
# (`adversarial.FOLLOWUP_TITLE`). When that issue names a merge and is later closed by a merged repair PR
# that changes product code (not tests or docs alone), the named merge is `broke_later`. An open issue
# keeps the row pending; closed without such a repair does not count as a repair. Durable rows judged
# before the rule deploy are read once more under it (REVIEW_FOLLOWUP_BACKFILL_PER_RUN a run).
REVIEW_FOLLOWUP_SEARCH_CAP = 100
REVIEW_FOLLOWUP_NOTE = "adversarial review follow-up issue"
REVIEW_FOLLOWUP_REREAD = "review-followup rule re-read"
REVIEW_FOLLOWUP_REREAD_RE = re.compile(
    re.escape(REVIEW_FOLLOWUP_REREAD) + r" \d{4}-\d{2}-\d{2} up to this verdict;?"
)
REVIEW_FOLLOWUP_REPO_COMPARE_REWIND = "durability-review-followup-repo-compare-rewind.done"
REVIEW_FOLLOWUP_RULE_FROM_TS = int(
    _dt.datetime(2026, 12, 24, 0, 0, 0, tzinfo=_dt.timezone.utc).timestamp()
)
REVIEW_FOLLOWUP_BACKFILL_PER_RUN = 300
REVIEW_FOLLOWUP_RECHECK_SWITCH = "ORCH_DURABILITY_REVIEW_FOLLOWUP_RECHECK"
_FOLLOWUP_TITLE_PREFIX = adversarial.FOLLOWUP_TITLE.split("{", 1)[0]
_REVIEW_FOLLOWUP_TITLE_RE = re.compile(re.escape(_FOLLOWUP_TITLE_PREFIX) + r"(?P<target>[^ @]+)")
_CLOSING_PR_COUNTS: dict[tuple[str, int], int | None] = {}
# THE RETRY HORIZON. A row GitHub has not answered about (its merge lookup, its revert check, or a
# fix-PR read that did not reach its merge) stays pending and is asked again by every run, for at
# most this long from the first run that left it unanswered; then it is closed as unjudgeable
# (RETRY_HORIZON_CLOSE). ONE constant for every such close and for the date the summary prints. The
# clock is per row in RETRY_CLOCKS, never from the merge, so a backlog row's first unanswered run
# cannot close it. Until 2026-10-05 only the fix-PR read had this bound (FIX_SEARCH_RETRY_DAYS).
RETRY_HORIZON_DAYS = 7
# Under $ORCH_STATE_DIR. It replaced durability-fix-search-retry.json; a clock left in that file is
# never read, so its row only retries longer, which is the safe direction.
RETRY_CLOCKS = "durability-retry-clocks.json"
# The post-merge recheck's errors reach the summary LINE and, past a bound, the exit code. From
# 2026-10-30 to 2026-12-10 a Brain connection leak put `[Errno 24] Too many open files` into
# `runtime_ac_post_merge.errors` (229, 227, 87 and 160 candidates in four runs). Every run exited 0
# and its line printed nothing about it, so the cadence's `_mark_fail` and ALERT never fired, and
# the failure stayed silent for 40 days until it killed the judging loop on 2026-12-12.
# Errnos that mean the HOST ran out of something, not that one candidate is bad: any one of them
# fails the run, because the next candidate, and the next step of the tick, will hit it too.
POST_MERGE_RESOURCE_ERRNOS = frozenset({_errno.EMFILE, _errno.ENFILE, _errno.ENOMEM, _errno.ENOSPC})
# A run fails when MORE than this share of the candidates it attempted ended in an error, counting
# only errors a rerun can clear. A ValueError is a spec or binding defect (the spec names another
# target, the source issue is not the merged PR's closing reference): no rerun changes it, it is
# printed, and it never counts towards this bound, or a stable defect would fail every run forever.
# The measured normal is 1-2 transient errors in about 1,230 attempts (2026-11 and 12 logs).
POST_MERGE_ERROR_SHARE = 0.5
# Why a spec is refused rather than rechecked. A FAIL reopens the spec's source issue, so the recheck
# acts only on the merged PR that closed that issue. Until 2026-12-14 these were ValueErrors: on that
# day's sweep they were 65 of 65 errors, the same specs every run (54 PRs that say "Refs #N" or
# repair an issue a later PR closes, 7 specs naming the PR itself, 4 with no same-repo issue).
UNBOUND_NOT_CLOSED = "pr does not close its source issue"
UNBOUND_SELF = "source issue is the pr itself"
UNBOUND_NO_ISSUE = "no same-repository source issue"
POST_MERGE_ERROR_MIN = (
    3  # and at least this many, so one timeout among two candidates is not an alarm
)
# UNBOUND_NOT_CLOSED needs a GitHub read to know, and until 2026-12-15 every sweep asked it again:
# 54 PRs a day in the 2026-12-14 tick run, whose issues GitHub shows closed by another PR or by
# hand. A merged PR's closing references do not move, so the answer is kept here, keyed by target AND source
# issue, and re-read once it is POST_MERGE_UNBOUND_RECHECK_S old: a spec whose binding changes no
# longer matches its entry and is read at once, a re-read that confirms the binding drops the
# entry, and an entry nothing re-reads for POST_MERGE_UNBOUND_FORGET_S is pruned.
POST_MERGE_UNBOUND = "post-merge-unbound.json"
POST_MERGE_UNBOUND_RECHECK_S = 7 * 86400
POST_MERGE_UNBOUND_FORGET_S = 30 * 86400
# What the fix-PR read wrote until 2026-10-04 when its 200 best matches did not name the merge, and
# the row was recorded `durable` anyway. The owner decided (2026-10-04) that every such row is read
# again over the window its own verdict covered. ONE string: the selection matches it and the
# re-check rewrites it away, so the population drains to a printed zero.
TRUNCATED_FIX_READ = "fix-PR search hit limit"
TRUNCATED_FIX_READ_RE = re.compile(re.escape(TRUNCATED_FIX_READ) + r"(?: \d+)?")
# Each re-checked row's state before the re-check, once per row; `--undo-truncated-recheck` restores
# it. Under $ORCH_STATE_DIR. "0" in the switch stops the selection, which an undo needs to stick.
TRUNCATED_RECHECK_UNDO = "durability-truncated-recheck-undo.jsonl"
TRUNCATED_RECHECK_SWITCH = "ORCH_DURABILITY_TRUNCATED_RECHECK"
# What the fix-PR read wrote until 2026-10-12 for a bare `#N` in a later fix PR, which made the row
# broke_later. Every such row is judged again under the stated-repair rule, over the window its own
# verdict covered. ONE pattern: the selection matches it and every re-check writes a note without
# it, so the population drains to a printed zero.
BARE_REFERENCE_NOTE = "names this change"
BARE_REFERENCE_RE = re.compile(r"later fix PR #\d+ " + re.escape(BARE_REFERENCE_NOTE))
# "0" stops the selection, which `--undo-truncated-recheck` (one undo log for both re-checks) needs
# to stick.
STATED_RECHECK_SWITCH = "ORCH_DURABILITY_STATED_RECHECK"
MAX_BASE_COMMITS = 100
EXPLICIT_MERGED_PR_RE = re.compile(r"\bPR\s+#(?P<num>\d+)\s+merged\b", re.IGNORECASE)
# A CLOSER-CORE CLOSURE ROW (closer_core.record_outcomes): run id `closer-core:*`, task type
# `issue_closure`, target the ISSUE, `merged` unset, and the closing PR named only in its note,
# "closer-core <disposition> (closed by <who>); PR #N". Until 2026-12-10 closer-core wrote
# `durability='durable'` on every one at record time (738 of 738), so this sweep never selected them
# and every reader of that label read a constant. closer-core now leaves the label pending once this
# constant is installed, and the sweep judges the PR the note names: a merge by the same classifier
# as any merge, a PR closed without merging as `abandoned` (the closure delivered nothing).
# `merged` stays unset on purpose: a merged=1 closure row would count the same PR a second time in
# every merged-run reader (periodic_report's merged/day, the receiver table) and, worded "PR #N
# merged", would join `_verifier_claims` and could make a learned run's unique PR claim ambiguous.
CLOSURE_TASK_TYPE = feedback.CLOSURE_TASK_TYPE
CLOSURE_RUN_PREFIX = feedback.CLOSURE_RUN_PREFIX
CLOSURE_NOTE_RE = re.compile(r"^closer-core \S+ \(closed by [^)]*\); PR #(?P<num>\d+)\b")
CLOSURE_UNMERGED = "closure_unmerged"  # find_merge's answer for a closure whose PR closed unmerged
# What sweep_durability writes when an issue-target row (including closer-core closures, which leave
# `merged` unset) is judged from a merged PR. Re-checks recover the judged PR from this note because
# the first verdict replaced the original closure/ingest note.
SWEEP_NOTE_PREFIX = "durability_sweep:"
JUDGED_PR_MARKER = "; judged #"
JUDGED_PR_NOTE_RE = re.compile(r"^durability_sweep:.*;\s*judged #(?P<num>\d+)\s*\(")
# A lookup whose PR IS the run's target: the target keeps the PR, so the note needs no marker.
TARGET_NAMES_PR = ("direct PR target", "injected state")
# The `how` a marker carries when the PR came from the row's own note (`find_merge` says the same).
NAMED_IN_NOTES = "named in the outcome notes"
# EVERY note the sweep writes over a row keeps the PR that row's previous note named
# (`_keep_named_pr`). Until 2026-12-16 only the first verdict on a merged row wrote the marker:
# an unjudgeable close, and the truncated and bare-reference re-checks, replaced it, and the PR was
# gone from the row. The marker never reads as `PR #N merged` (EXPLICIT_MERGED_PR_RE), so keeping
# it cannot add a run to `_verifier_claims`, which assigns run credit.
# Every field classify_durability reads, so a direct PR target costs ONE `gh pr view`.
PR_FIELDS = (
    "number,state,mergedAt,closedAt,mergeCommit,baseRefName,headRefName,title,files,"
    "closingIssuesReferences"
)
# What GitHub prints when a number is not a pull request: here, an ISSUE target. The only failure
# text the resolver reads; any other failure means GitHub did not answer, never "no PR".
GH_NOT_A_PULL_REQUEST = "Could not resolve to a PullRequest"
# PRs listed per own branch. A branch carrying this many cannot be read whole, so its merge is
# ambiguous rather than guessed.
OWN_BRANCH_PR_LIMIT = 30
# A merge an outcome recorded landed before ingest wrote the row; this allows for the local clock
# running behind GitHub's.
INGEST_CLOCK_SKEW_S = 3600

# What judges a row the sweep leaves pending. A pending row is BLOCKING: it still scores as a
# provisional PASS. It is DRAINABLE only when one of these will judge it; anything else is
# reported as undrainable, which a correct sweep never produces.
DRAIN_GRACE = "grace"  # the merge is younger than GRACE_DAYS: judged on a known date
# GitHub did not answer the merge lookup or the revert check: asked again next run, closed
# unjudgeable on a known date.
DRAIN_RETRY = "retry"
# The fix-PR read did not reach the merge: re-read next run, closed unchecked on a known date.
DRAIN_FIX_SEARCH = "fix_search"
DRAIN_REPAIR_READER = "repair_reader"
DRAIN_ACTING_RUN = "acting_run"  # a role run: its verdict propagates when its acting run's lands
DRAINS = (DRAIN_GRACE, DRAIN_RETRY, DRAIN_FIX_SEARCH, DRAIN_REPAIR_READER, DRAIN_ACTING_RUN)
# The drains that wait on GitHub to answer, and how a row in one closes RETRY_HORIZON_DAYS after
# the first run that left it unanswered: (failure class, what its note says it waited since).
# Until 2026-10-05 DRAIN_RETRY had no horizon, so a row GitHub never answers about (a renamed or
# deleted repository, lost access, a query GitHub always rejects) stayed pending forever, scoring
# as a provisional PASS and counted drainable. An unanswered revert check closes as
# UNJUDGEABLE_MERGE, the class an answered revert check that cannot decide already closes as
# (`_revert_drain` None). BROKE_LATER_UNCHECKED would be false there: a revert check is left to
# retry only after the fix-PR read covered the merge.
RETRY_HORIZON_CLOSE = {
    DRAIN_RETRY: (feedback.UNJUDGEABLE_MERGE, "unanswered since"),
    DRAIN_FIX_SEARCH: (feedback.BROKE_LATER_UNCHECKED, "unread since"),
    DRAIN_REPAIR_READER: (feedback.BROKE_LATER_UNCHECKED, "unread since"),
}
# The summary key holding a dated drain's earliest date, and the words the line prints it with.
DRAIN_DATES = {
    DRAIN_GRACE: ("next_grace_drain", "next grace drain"),
    DRAIN_RETRY: ("next_retry_close", "next retry close"),
    DRAIN_FIX_SEARCH: ("next_fix_search_close", "next unread close"),
    DRAIN_REPAIR_READER: ("next_reader_close", "next reader close"),
}
VERDICTS = ("durable", "reverted", "reopened", "abandoned", "broke_later")

# The revert check's notes that mean nothing answered, so a later run may get an answer. Any other
# note on an undecided check means it answered and still cannot decide (both searches past their
# limits), which no rerun changes: that row is closed as unjudgeable instead of skipped forever.
REVERT_SEARCH_FAILED = "revert PR search failed"
BASE_SCAN_FAILED = "base commit scan failed"
BASE_BRANCH_UNKNOWN = "missing base branch"
REVERT_RESOLVER_AMBIGUOUS = "revert resolver ambiguous"
UNANSWERED_REVERT_NOTES = frozenset(
    {REVERT_SEARCH_FAILED, BASE_SCAN_FAILED, BASE_BRANCH_UNKNOWN, REVERT_RESOLVER_AMBIGUOUS}
)


def _pending_merged_runs() -> list[dict]:
    """Runs whose outcome is a merged PR but durability has not been resolved yet, and closer-core
    closure rows (`CLOSURE_NOTE_RE`) still pending: their PR is read from the note, never `merged`.
    """
    with feedback._conn() as c:
        rows = c.execute(
            "SELECT r.run_id, r.target, r.mode, r.pr_number, COALESCE(o.notes,''), r.agent, r.ts, "
            "o.durability_checked_ts, r.task_type "
            "FROM runs r JOIN outcomes o ON r.run_id=o.run_id "
            "WHERE COALESCE(o.durability,'pending')='pending' AND (o.merged=1 "
            "OR (o.merged IS NULL AND r.task_type=? AND substr(r.run_id,1,?)=?)) "
            "ORDER BY r.ts ASC",
            (CLOSURE_TASK_TYPE, len(CLOSURE_RUN_PREFIX), CLOSURE_RUN_PREFIX),
        ).fetchall()
    return [
        {
            "run_id": rid,
            "target": target,
            "mode": mode,
            "pr_number": prn,
            "notes": notes,
            "agent": agent,
            "ts": ts,
            # When ingest recorded the merge: the merge it saw cannot have landed later than this.
            "recorded_ts": recorded,
            "task_type": task_type,
        }
        for rid, target, mode, prn, notes, agent, ts, recorded, task_type in rows
    ]


def _acting_runs(run_id: str) -> list[tuple[str, str]]:
    """(acting run, its durability) for each run this one influenced as an ACCEPTED role.

    A role run is not judged here. `feedback` copies the acting run's outcome onto it, durability
    and an excluded class included, whenever that run's outcome is recorded. A role run's target is
    a role label such as `triage:4-items`, so the sweep could never look it up: the three that were
    pending sat skipped for "missing or invalid mergedAt" on every run since August.
    """
    with feedback._conn() as c:
        return [
            (str(target), str(durability or "pending"))
            for target, durability in c.execute(
                "SELECT e.target_run_id, o.durability FROM influence_edges e "
                "LEFT JOIN outcomes o ON o.run_id=e.target_run_id "
                "WHERE e.source_run_id=? AND e.influence_type='role' AND e.accepted=1 "
                "ORDER BY e.created_ts, e.edge_id",
                (run_id,),
            )
        ]


def _current_durability(run_id: str) -> str:
    with feedback._conn() as c:
        row = c.execute("SELECT durability FROM outcomes WHERE run_id=?", (run_id,)).fetchone()
    return str((row[0] if row else None) or "pending")


def _verifier_claims() -> tuple[dict, dict]:
    """(PR owners, delivery references): resolve each merged outcome's explicit delivery.

    A source-issue run references its delivery PR; it is not that PR's own run.
    Keep that historical credit, like replacement credit, as a fallback when no
    direct PR owner exists. A PR verdict never certifies the source issue's scope.
    """
    with feedback._conn() as c:
        rows = c.execute(
            "SELECT r.run_id,r.target,r.source,COALESCE(o.notes,'') "
            "FROM runs r JOIN outcomes o ON r.run_id=o.run_id "
            "WHERE o.merged=1 ORDER BY r.ts ASC"
        ).fetchall()
    found: dict[tuple[str, int], set[str]] = {}
    inherited: dict[tuple[str, int], set[str]] = {}
    for run_id, target, source, notes in rows:
        repo, number = provision.parse_target(str(target or ""))
        target_number = number
        if not repo:
            continue
        claims = found
        if source != "keepalive":
            explicit = _explicit_merged_pr_target(str(target or ""), notes)
            if not explicit:
                continue
            repo, number = provision.parse_target(explicit)
            if notes.startswith(outcomes.REPLACEMENT_CREDIT) or number != target_number:
                claims = inherited
        if number is not None:
            claims.setdefault((repo.lower(), int(number)), set()).add(str(run_id))
    return found, inherited


def _merged_verifier_candidates() -> dict[tuple[str, int], set[str]]:
    """Prefer a PR's own projection over source-issue/replacement delivery references.

    Multiple owners (or multiple references without an owner) remain ambiguous.
    Selection neither deletes delivery credit nor marks source requirements PASS.
    """
    found, inherited = _verifier_claims()
    for key, run_ids in inherited.items():
        found.setdefault(key, run_ids)
    return found


def verifier_candidate_run_ids(
    repo: str, number: int, *, prospective_run_id: str | None = None
) -> set[str]:
    """A PR marker can credit one run only when its Brain mapping is unique. A prospective run is
    the PR's own run being recorded, so a run that only inherited the PR yields to it."""
    found, inherited = _verifier_claims()
    key = (repo.lower(), int(number))
    candidates = set(found.get(key, set()))
    if prospective_run_id:
        candidates.add(prospective_run_id)
    elif not candidates:
        candidates = set(inherited.get(key, set()))
    return candidates


def _missing_verifier_runs() -> list[tuple[str, str, int]]:
    """Refresh exact unique deliveries, including previously NON_PASS durable rows."""
    candidates = _merged_verifier_candidates()
    with feedback._conn() as c:
        missing = {row[0] for row in c.execute("SELECT run_id FROM outcomes WHERE merged=1")}
    return [
        (run_id, repo, number)
        for (repo, number), run_ids in candidates.items()
        if len(run_ids) == 1
        for run_id in run_ids
        if run_id in missing
    ]


VERIFIER_REFRESH_BATCH = 50


def _verifier_refresh_batch(rows):
    """A non-authoritative fair cursor scoped to the actual connected database."""
    with feedback._conn() as connection:
        databases = connection.execute("PRAGMA database_list").fetchall()
    database = next((row[2] for row in databases if row[1] == "main" and row[2]), None)
    path = Path(database + ".verifier-refresh.json") if database else None
    cursor = ""
    problem = None
    if path is not None:
        try:
            if path.stat().st_size > 4096:
                raise ValueError("refresh cursor exceeds bound")
            value = json.loads(path.read_text())
            if not isinstance(value, dict) or not isinstance(value.get("after"), str):
                raise ValueError("refresh cursor malformed")
            cursor = value["after"]
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            problem = type(exc).__name__
    ordered = sorted(rows)
    start = next((i for i, row in enumerate(ordered) if row[0] > cursor), 0)
    rotated = ordered[start:] + ordered[:start]
    return rotated[:VERIFIER_REFRESH_BATCH], path, problem


def _save_verifier_refresh_cursor(path, row):
    if path is None:
        return None
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(prefix=".verifier-refresh-", dir=path.parent)
        with os.fdopen(descriptor, "w") as handle:
            json.dump({"after": row[0]}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        return None
    except OSError as exc:
        return type(exc).__name__
    finally:
        if temporary is not None:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                pass


def refresh_verifier_verdicts(*, dry_run: bool = False, _fetch_fn=None) -> dict:
    """Bounded fair exact-merge lifecycle refresh, including later invalidated PASS."""
    fetch = _fetch_fn or verifier_evidence.fetch_lifecycle
    candidates = _missing_verifier_runs()
    rows, cursor_path, cursor_problem = _verifier_refresh_batch(candidates)
    by_repo: dict[str, set[int]] = {}
    for _run_id, repo, number in rows:
        by_repo.setdefault(repo, set()).add(number)
    decisions = {}
    fetch_errors = {}
    attempted_repos = set()
    for repo, numbers in by_repo.items():
        attempted_repos.add(repo)
        try:
            decisions.update(
                {
                    (repo, number): decision
                    for number, decision in fetch(repo, sorted(numbers)).items()
                }
            )
        except Exception as exc:
            fetch_errors[repo] = type(exc).__name__
    attempted = [row for row in rows if row[1] in attempted_repos]
    recorded = 0
    for run_id, repo, number in rows:
        decision = decisions.get((repo, number))
        if not isinstance(decision, dict):
            continue
        valid = verifier_evidence.decision_matches_identity(
            decision, repo, number, decision.get("head_sha"), decision.get("evaluated_sha")
        ) or verifier_evidence._valid_state(
            decision, repo, number, decision.get("head_sha"), decision.get("evaluated_sha")
        )
        if not valid and not verifier_evidence.is_unusable_observation(decision, repo, number):
            continue
        if dry_run:
            recorded += 1
        elif verifier_evidence.record_decision(run_id, repo, number, decision):
            recorded += 1
    completed_prefix = []
    for row in rows:
        if row[1] not in attempted_repos:
            break
        completed_prefix.append(row)
    if completed_prefix and not dry_run:
        cursor_problem = (
            _save_verifier_refresh_cursor(cursor_path, completed_prefix[-1]) or cursor_problem
        )
    return {
        "verifier_checked": len(attempted),
        "verifier_recorded": recorded,
        "verifier_remaining": max(0, len(candidates) - len(attempted)),
        **({"verifier_cursor_error": cursor_problem} if cursor_problem else {}),
        **({"verifier_refresh_errors": fetch_errors} if fetch_errors else {}),
    }


def _explicit_merged_pr_target(target: str, notes: str | None) -> str | None:
    repo, _num = provision.parse_target(target)
    if not repo:
        return None
    match = EXPLICIT_MERGED_PR_RE.search(notes or "")
    if not match:
        return None
    return f"{repo}#{int(match.group('num'))}"


def _closure_pr_target(run: dict) -> str | None:
    """The PR a closer-core closure row's note names, in the target's repository (closer-core's
    target repo is the PR's: `t['repo']`), or None for any other row."""
    if run.get("task_type") != CLOSURE_TASK_TYPE:
        return None
    if not str(run.get("run_id") or "").startswith(CLOSURE_RUN_PREFIX):
        return None
    repo, _num = provision.parse_target(str(run.get("target") or ""))
    match = CLOSURE_NOTE_RE.match(run.get("notes") or "")
    if not repo or not match:
        return None
    return f"{repo}#{int(match.group('num'))}"


def _judged_pr_target(target: str, notes: str | None) -> str | None:
    """The PR a previous durability_sweep verdict recorded in the outcome notes."""
    repo, _num = provision.parse_target(str(target or ""))
    if not repo:
        return None
    match = JUDGED_PR_NOTE_RE.match(notes or "")
    if not match:
        return None
    return f"{repo}#{int(match.group('num'))}"


def _state_lookup_target(run: dict) -> str:
    """Use an explicitly recorded merged PR when the run target was the source issue."""
    return (
        _judged_pr_target(run["target"], run.get("notes"))
        or _explicit_merged_pr_target(run["target"], run.get("notes"))
        or _closure_pr_target(run)
        or run["target"]
    )


def _keep_named_pr(
    run: dict, notes: str, *, pr_number: int | None = None, how: str | None = None
) -> str:
    """`notes` carrying the PR this row is about, when its target does not name it.

    `pr_number` and `how` are what this write's own lookup found. Without them, the PR is the one
    the row's previous note named (`_state_lookup_target`), so a verdict never removes it.
    """
    if how in TARGET_NAMES_PR:
        return notes
    if pr_number is None:
        named = _state_lookup_target(run)
        if named == run["target"]:
            return notes
        pr_number, how = provision.parse_target(named)[1], NAMED_IN_NOTES
    if pr_number is None or provision.parse_target(run["target"])[1] == int(pr_number):
        return notes  # GitHub numbers issues and PRs together: the target is this PR
    match = JUDGED_PR_NOTE_RE.match(notes or "")
    if match and int(match.group("num")) == int(pr_number):
        return notes
    return f"{notes}{JUDGED_PR_MARKER}{int(pr_number)} ({how or NAMED_IN_NOTES})"


def post_merge_candidates() -> dict[tuple[str, int], set[str]]:
    """The post-merge recheck's population: every merged PR the Brain recorded a delivery of.

    The verifier claims (`_merged_verifier_candidates`), and then the PR each merged row is looked
    up by (`_state_lookup_target`: the PR a verdict judged, the PR the note names, or the target).
    Until 2026-12-16 the recheck took the claims alone. A claim needs `PR #N merged` in a
    non-keepalive row's note, and the durability verdict replaces that note, so once a run was
    judged its PR left the recheck for good: on 2026-12-14, 51 merged verifier PRs with a spec and
    no receipt (Counter_Risk#1256 among them) could never be rechecked. A merged PR has a spec
    whatever its note says, and the recheck reads the binding from the spec and from GitHub.

    The run ids only order the drain (`post_merge_queue`); nothing here assigns credit, so the
    claims, and every credit reader built on them, are left exactly as they are. A recovered PR
    joins with the runs that name it; a claimed PR keeps its claimants.
    """
    candidates = {key: set(run_ids) for key, run_ids in _merged_verifier_candidates().items()}
    with feedback._conn() as c:
        rows = c.execute(
            "SELECT r.run_id, r.target, COALESCE(o.notes,''), r.task_type "
            "FROM runs r JOIN outcomes o ON r.run_id=o.run_id WHERE o.merged=1"
        ).fetchall()
    recovered: dict[tuple[str, int], set[str]] = {}
    for run_id, target, notes, task_type in rows:
        run = {"run_id": run_id, "target": str(target or ""), "notes": notes}
        run["task_type"] = task_type
        repo, number = provision.parse_target(_state_lookup_target(run))
        if not repo or number is None:
            continue
        key = (repo.lower(), int(number))
        if key not in candidates:
            recovered.setdefault(key, set()).add(str(run_id))
    candidates.update(recovered)
    return candidates


def _parse_gh_ts(value: str | None) -> int | None:
    if not value:
        return None
    try:
        dt = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return int(dt.timestamp())
    except Exception:
        return None


def _age_days(ts: int, now: int) -> int:
    return max(0, int((now - ts) // SECONDS_PER_DAY))


def _run_json(args: list[str], *, timeout: int = 30) -> object | None:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except Exception:
        return None


def _gh_throttle(resource: str) -> None:
    """Pace/defer against the shared GitHub rate budget (gh_capacity) when ORCH_GH_THROTTLE=1;
    no-op + fail-open otherwise so the sweep never breaks on a missing/erroring module."""
    try:
        import gh_capacity

        gh_capacity.throttle_if_enabled(resource)
    except Exception:
        pass


def _gh_answer(args: list[str], *, timeout: int = 30) -> tuple[object | None, str | None]:
    """(parsed JSON, None) when gh answered; (None, what went wrong) when it did not."""
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "gh timed out"
    if r.returncode != 0:
        return None, (r.stderr or r.stdout or "").strip()[:300] or f"gh exited {r.returncode}"
    try:
        return json.loads(r.stdout), None
    except Exception:
        return None, "gh printed no JSON"


def _own_branch(run: dict, number: int) -> str | None:
    """The branch THIS run's own work landed on, when its target is an issue.

    A local delegate works on `orchestrator/issue-N` (provision.provision_worktree). A remote one
    labels the issue `agent:<X>` and keepalive opens `<X>/issue-N`. Exact names only: widening to
    `<X>/issue-N-*` was measured on 2026-10-04 and would credit other runs' PRs (#411).
    """
    if outcomes.is_local_delegate(run.get("mode"), run.get("target")):
        return f"orchestrator/issue-{number}"
    agent = str(run.get("agent") or "").strip()
    return f"{agent}/issue-{number}" if agent else None


def _found(pr: dict, repo: str, how: str) -> dict:
    return {"status": "found", "pr": {**pr, "repo": pr.get("repo") or repo}, "how": how}


def _unanswered(reason: str) -> dict:
    return {"status": "unanswered", "reason": reason}


def _unjudgeable(reason: str) -> dict:
    return {"status": "unjudgeable", "reason": reason}


def _pr_record(obj: object) -> dict | None:
    """A PR record GitHub answered with, or None. A record needs a state to be an answer."""
    return obj if isinstance(obj, dict) and isinstance(obj.get("state"), str) else None


def find_merge(run: dict, *, _gh=None, now: int | None = None) -> dict:
    """THE merge this merged outcome recorded: found exactly, or a definite reason it cannot be.

    Outcome ingest never stored which PR it credited. `runs.pr_number` is NULL for a local delegate
    and holds the ISSUE number for a remote one, and the ingest note says only "PR merged". So the
    merge is found again here, and it must be the SAME merge or none: a durable verdict on another
    run's merge is a false success the learner cannot see.

    Three answers, and only the first leads to a verdict:
    - found: the target is itself a PR (or the outcome notes name "PR #N merged") and it merged;
      or the target is an issue and exactly ONE merge on the run's own branch landed after the run
      started and no later than its outcome was recorded.
    - unanswered: GitHub did not answer. The next sweep asks again.
    - unjudgeable: GitHub answered and no such merge exists. No rerun changes that.

    Until 2026-10-04 the sweep fetched merge details by the TARGET number, which for an issue
    target is not a PR, and took the newest PR on a branch rather than the merged one. 101 rows sat
    skipped for a merge SHA the sweep never asked for, and 10 for a merge time it never found.
    """
    gh = _gh or _gh_answer
    target = _state_lookup_target(run)
    named_in_notes = target != run["target"]
    repo, number = provision.parse_target(str(target or ""))
    if not repo or number is None:
        return _unjudgeable(
            f"no repository target ({run['target']!r}) and no acting run to inherit a verdict from"
        )
    _gh_throttle("graphql")
    answer, error = gh(["gh", "pr", "view", str(number), "-R", repo, "--json", PR_FIELDS])
    pr = _pr_record(answer)
    if pr is not None:
        how = "named in the outcome notes" if named_in_notes else "direct PR target"
        if pr["state"].upper() == "MERGED" or pr.get("mergedAt"):
            return _found(pr, repo, how)
        if pr["state"].upper() == "CLOSED" and _closure_pr_target(run):
            # A closure recorded no merge; its PR closing unmerged is the answer, not a mismatch.
            return {"status": CLOSURE_UNMERGED, "pr": {**pr, "repo": repo}}
        return _unjudgeable(
            f"the row recorded a merge, and PR #{number} ({how}) reads {pr['state']} with no merge"
        )
    if answer is not None or not error or GH_NOT_A_PULL_REQUEST not in error:
        return _unanswered(
            f"PR lookup for {repo}#{number} did not answer: {error or 'no PR record'}"
        )
    if named_in_notes:
        return _unjudgeable(f"the outcome notes name PR #{number}, and it is not a pull request")
    branch = _own_branch(run, number)
    if branch is None:
        return _unjudgeable(f"{repo}#{number} is an issue and no agent names the run's own branch")
    _gh_throttle("graphql")
    listed, error = gh(
        [
            "gh",
            "pr",
            "list",
            "-R",
            repo,
            "--head",
            branch,
            "--state",
            "all",
            "--json",
            "number,state,mergedAt",
            "--limit",
            str(OWN_BRANCH_PR_LIMIT),
        ]
    )
    prs = [_pr_record(item) for item in listed] if isinstance(listed, list) else None
    if prs is None or any(item is None for item in prs):
        return _unanswered(f"PR list for {repo} {branch} did not answer: {error or 'no PR list'}")
    records = [item for item in prs if item is not None]
    if len(records) >= OWN_BRANCH_PR_LIMIT:
        return _unjudgeable(f"{branch} carries {len(records)}+ PRs; its merge cannot be read whole")
    started = int(run.get("ts") or 0)
    # A missing observation time is not evidence that this historical run saw a later merge.
    # Direct/note-named PRs above remain attributable without this issue-branch window.
    if not run.get("recorded_ts"):
        return _unjudgeable("missing outcome recording time; own-branch merge window is unknown")
    recorded = int(run["recorded_ts"]) + INGEST_CLOCK_SKEW_S
    merges = [item for item in records if item["state"].upper() == "MERGED"]
    in_window = [
        item for item in merges if started <= (_parse_gh_ts(item.get("mergedAt")) or -1) <= recorded
    ]
    if len(in_window) == 1:
        _gh_throttle("graphql")
        merged = int(in_window[0]["number"])
        answer, error = gh(["gh", "pr", "view", str(merged), "-R", repo, "--json", PR_FIELDS])
        detail = _pr_record(answer)
        if detail is None:
            return _unanswered(f"PR #{merged} on {branch} did not answer: {error or 'no record'}")
        return _found(detail, repo, f"the one merge on {branch}")
    names = ", ".join(f"#{item.get('number')} at {item.get('mergedAt')}" for item in merges)
    if in_window:
        return _unjudgeable(
            f"{len(in_window)} merges on {branch} fall in the run's window ({names})"
        )
    if merges:
        return _unjudgeable(
            f"the merges on {branch} ({names}) land before the run started or after its outcome "
            "was recorded; the merge this row recorded is not the run's own"
        )
    if records:
        return _unjudgeable(
            f"{branch} has {len(records)} PR(s) and none merged; the merge this row recorded is "
            "another branch's"
        )
    return _unjudgeable(f"no PR on {branch}; the merge this row recorded is another branch's")


def _merge_sha(pr: dict) -> str | None:
    mc = pr.get("mergeCommit")
    if isinstance(mc, dict):
        return mc.get("oid") or mc.get("sha")
    if isinstance(mc, str):
        return mc
    return pr.get("mergeCommitOid") or pr.get("merge_sha") or pr.get("mergeCommitSha")


def _default_branch(repo: str) -> str | None:
    try:
        r = subprocess.run(
            [
                "gh",
                "repo",
                "view",
                repo,
                "--json",
                "defaultBranchRef",
                "-q",
                ".defaultBranchRef.name",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


def _contains_ref(text: str, number: int) -> bool:
    return re.search(rf"(?<!\d)#{number}(?!\d)", text or "") is not None


# THE STATED-REPAIR RULE (2026-10-12). Until then any fix-titled later PR whose text contained `#N`
# made N broke_later. Read against the text around each reference, 87 of the 129 (merge, naming PR)
# pairs behind the 134 live broke_later rows named N as a sibling, a rebase base, a coverage-round
# target or a "Related Issues/PRs" link, and 14 more said nothing either way; 28 stated a repair.
# A fix PR's text now counts against N only where a sentence naming N says this PR repairs, follows
# up, reverts or corrects it. Each mention is read in its own sentence, as one of three relations.
REF_REPAIR = "repair"  # the sentence says this PR repairs / follows up / reverts N
REF_NOT_REPAIR = "not_repair"  # the sentence says what N is to this PR, and it is not a repair
REF_UNSTATED = "unstated"  # N is named and the sentence says neither
# _fix_followup_status's answer when the read covered the merge, nothing stated a repair, and some
# fix PR named it without saying how. ITS OWN VALUE, never None: None means "the read did not reach
# this merge", which a later run can answer. Nothing can answer this one, so the sweep closes it as
# unjudgeable (BROKE_LATER_UNSTATED). Unknown is never durable.
UNSTATED_REFERENCE = "unstated_reference"
# A fix PR's text matches the stated-repair vocabulary; two readers must confirm a fault repair
# before the sweep writes `broke_later` (2026-12-24, issue #2011).
STATED_REPAIR = "stated_repair"
STATED_REPAIR_NOTE = "states it repairs"
STATED_REPAIR_REREAD = "stated-repair reader re-read"
READER_RECHECK_SWITCH = "ORCH_DURABILITY_STATED_REPAIR_READER_RECHECK"
READER_BACKFILL_PER_RUN = 300
READER_OFFLOADS_PER_RUN_ENV = "ORCH_DURABILITY_STATED_REPAIR_READER_OFFLOADS_PER_RUN"
READER_WALL_SECONDS_ENV = "ORCH_DURABILITY_STATED_REPAIR_READER_WALL_S"
# Paid reader offloads per sweep tick (two per pair). Rows left unread stay in DRAIN_REPAIR_READER.
READER_OFFLOADS_PER_RUN = int(os.environ.get(READER_OFFLOADS_PER_RUN_ENV, "100"))
READER_WALL_SECONDS_PER_RUN = int(os.environ.get(READER_WALL_SECONDS_ENV, "600"))


class _ReaderOffloadBudget:
    """Caps stated-repair reader offloads and optional wall time for one sweep run."""

    def __init__(self, *, max_offloads: int, wall_seconds: int) -> None:
        self._remaining = max(0, int(max_offloads))
        self._wall_limit = float(wall_seconds) if wall_seconds and wall_seconds > 0 else None
        self._reading_seconds = 0.0
        self.exhausted = False
        self.offloads_used = 0
        self.answered = 0
        self.unanswered: Counter[str] = Counter()  # "agent: reason" -> times

    def note(self, agent: str, result: dict | None) -> None:
        relation, reason = stated_repair_reader.answer_or_reason(result)
        if relation:
            self.answered += 1
        else:
            self.unanswered[f"{agent}: {reason}"] += 1

    def _over_reading_wall(self) -> bool:
        return self._wall_limit is not None and self._reading_seconds >= self._wall_limit

    def record_reading(self, seconds: float) -> None:
        if seconds <= 0:
            return
        self._reading_seconds += seconds
        if self._over_reading_wall():
            self.exhausted = True

    def take(self) -> bool:
        if self.exhausted:
            return False
        if self._remaining <= 0:
            self.exhausted = True
            return False
        if self._over_reading_wall():
            self.exhausted = True
            return False
        self._remaining -= 1
        self.offloads_used += 1
        if self._remaining <= 0:
            self.exhausted = True
        return True


def _gated_reader_fn(reader_fn, budget: _ReaderOffloadBudget):
    def gated(agent: str, prompt: str):
        if not budget.take():
            return None
        fn = reader_fn or stated_repair_reader._default_offload
        started = time.monotonic()
        try:
            result = fn(agent, prompt)
        finally:
            budget.record_reading(time.monotonic() - started)
        budget.note(agent, result)
        return result

    return gated


# A sentence that says what N is to this PR, and that it is not a repair: built on, rebased onto,
# independent of, or named as background. Read before the repair vocabulary, so "#3728
# independently repairs the verifier findings" stays a sibling.
_NOT_REPAIR_MARKERS = re.compile(
    r"\brebas(?:e|ed|es|ing)\b|\bstack(?:ed|s)?\s+on\b|\bindependent(?:ly)?\b|\bnot\s+replace\b"
    r"|\bnot\s+changed\s+here\b|\bpre-?existing\b|\boriginally\s+merged\b",
    re.IGNORECASE,
)
# The repair vocabulary. `{ref}` is the reference itself; each pattern is matched inside ONE sentence
# that names N, so a word elsewhere in the body never attaches to the reference.
_REPAIR_PATTERNS = tuple(
    pattern.replace("{ref}", r"\#N")
    for pattern in (
        r"\bfollow[- ]?ups?\b.*{ref}",  # "Bounded follow-up to merged #1549"
        r"{ref}\W{0,3}follow[- ]?up",  # "(#1540 follow-up)"
        r"\brevert\w*\b.*{ref}",
        # "A regression I introduced in #3251"; never "regression tests for #457", which tests the
        # change rather than repairing it (the title search admits such PRs since 2026-12-14).
        r"\bregress(?!ion[- ]?tests?\b)\w*\b.*{ref}",
        r"\bintroduced\s+(?:in|by)\s+(?:merged\s+)?(?:PR\s+)?{ref}",
        r"\b(?:unbreak\w*|broken|broke)\b.*{ref}",  # "unbreak ... after #5912"
        r"{ref}.*\bbr(?:oke|eaks)\b",
        r"\brepair\w*\b.*{ref}",  # "This repairs the consumer rollout started by #3379"
        # "Restore the LMS formatting gate for #853"; never "does not restore #457".
        r"(?<!\bnot )(?<!n't )(?<!never )\brestor(?:e|es|ed|ing)\b.*{ref}",
        r"{ref}.*\brepairs?\b",  # "PR #3169 merged ...; this PR repairs ..."
        r"\bcorrect(?:s|ed|ing|ion)\b.*{ref}",
        r"{ref}.*\bcorrection\b",
        r"{ref}\s+(?:leaves|left)\b",  # "Merged PR #3247 leaves two active review findings"
        r"{ref}.*\btraded\s+away\b",
        r"\b(?:concerns?|review\s+findings?)\b.*{ref}",  # "concern in merged #544"
        r"{ref}.*\b(?:concerns?|review\s+findings?)\b",  # "#564 returned CONCERNS"
        r"\bfix(?:es)?\s+{ref}",  # "Fixes #42"
        r"\bfix(?:es)?\b.*\b(?:after|from)\s+(?:merged\s+)?(?:PR\s+)?{ref}",
        r"\bloose\s+ends?\b.*{ref}",  # "Two loose ends from the onboarding (#3158 / #3159)"
        r"\bfinding\b.*\bdiscovered\s+(?:on|in)\s+{ref}",  # "the live finding discovered on #3169"
    )
)
# Sentence ends, blank lines, and a line break before a list item, heading, quote or table row. A
# bare line break is a hard wrap INSIDE a sentence, and splitting there cut "... added by #3189
# counts a run that compared nothing as" from the rest of its sentence.
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?;])\s+|\n\s*\n|\n(?=\s*(?:[-*+>|#]|\d+[.)]))")


def _ref_pattern(number: int) -> str:
    """`#N` as a reference to THIS repository's N: a qualified `other/Repo#N` is someone else's."""
    return rf"(?:(?P<qual>[\w.-]+(?:/[\w.-]+)?)(?=#))?#{number}(?!\d)"


def _mentions(sentence: str, number: int, repo: str | None) -> bool:
    for match in re.finditer(_ref_pattern(number), sentence):
        qual = match.group("qual")
        if not qual or repo is None or qual.split("/")[-1].lower() == repo.split("/")[-1].lower():
            return True
    return False


def _sentence_relation(sentence: str, number: int) -> str:
    """How ONE sentence that names N relates this PR to it."""
    if re.fullmatch(rf"\s*[-*]\s*\[?[\w./-]*#{number}\]?(?:\([^)]*\))?\s*", sentence):
        return REF_NOT_REPAIR  # a bare "Related Issues/PRs" link line
    if _NOT_REPAIR_MARKERS.search(sentence):
        return REF_NOT_REPAIR
    flat = re.sub(rf"[\w./-]*#{number}(?!\d)", "#N", sentence)
    if any(re.search(pattern, flat, re.IGNORECASE) for pattern in _REPAIR_PATTERNS):
        return REF_REPAIR
    return REF_UNSTATED


def reference_relation(text: str, number: int, repo: str | None = None) -> tuple[str | None, str]:
    """(relation, the deciding sentence) for every mention of N in a fix PR's title and body.

    REF_REPAIR when ANY sentence naming N states a repair; else REF_UNSTATED when any says nothing;
    else REF_NOT_REPAIR; None when the text does not name N at all.
    """
    found: dict[str, str] = {}
    for sentence in _SENTENCE_SPLIT.split(text or ""):
        if sentence.strip() and _mentions(sentence, number, repo):
            found.setdefault(_sentence_relation(sentence, number), sentence.strip())
    for relation in (REF_REPAIR, REF_UNSTATED, REF_NOT_REPAIR):
        if relation in found:
            return relation, found[relation]
    return None, ""


def _excerpt(sentence: str, limit: int = 140) -> str:
    flat = " ".join(sentence.split()).replace('"', "'")
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def _fetch_repo_revert_prs(repo: str) -> tuple[list | None, bool]:
    """Repo-wide 'Revert in:title' SEARCH (rate: REST search = 30/min).

    The result is identical for every PR in the repo, so callers cache it per repo and
    match locally — a bulk sweep over N PRs in a repo then costs ONE search, not N.
    Returns (merged_revert_prs, hit_limit); the list is None on search failure.
    """
    _gh_throttle("search")  # SEARCH = 30/min, the binding constraint on bulk sweeps
    arr = _run_json(
        [
            "gh",
            "pr",
            "list",
            "-R",
            repo,
            "--state",
            "merged",
            "--search",
            "Revert in:title",
            "--json",
            "number,title,body",
            "--limit",
            str(MAX_REVERT_PRS),
        ]
    )
    if not isinstance(arr, list):
        return None, False
    return arr, len(arr) >= MAX_REVERT_PRS


def _search_ts(ts: int) -> str:
    """A moment in GitHub search syntax: UTC, to the second."""
    return _dt.datetime.fromtimestamp(int(ts), _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fetch_repo_fix_prs(
    repo: str, since_ts: int, until_ts: int | None = None
) -> tuple[list | None, bool]:
    """ONE search: the repair-titled PRs (REPAIR_TITLE_WORDS) merged in [since, until], open-ended
    when until is None.

    Returns (merged_fix_prs, complete); the list is None when the search did not answer. Complete
    means fewer than FIX_SEARCH_CAP came back, which is the whole window. The window is ONE range
    qualifier on purpose: GitHub does not AND two `merged:` qualifiers (`merged:>=A merged:<B`
    returned the repository's all-time count, 1,185, on 2026-10-04).
    """
    _gh_throttle("search")  # SEARCH = 30/min, the binding constraint on bulk sweeps
    until = "*" if until_ts is None else _search_ts(until_ts)
    arr = _run_json(
        [
            "gh",
            "pr",
            "list",
            "-R",
            repo,
            "--state",
            "merged",
            "--search",
            f"{_repair_title_terms()} merged:{_search_ts(since_ts)}..{until}",
            "--json",
            "number,title,body,createdAt,mergedAt,mergeCommit,closingIssuesReferences",
            "--limit",
            str(FIX_SEARCH_CAP),
        ],
        timeout=180,
    )
    if not isinstance(arr, list):
        return None, False
    return arr, len(arr) < FIX_SEARCH_CAP


def read_fix_window(repo: str, since_ts: int, *, now: int, _fetch=None) -> dict:
    """Every fix PR merged from `since_ts` to now, read whole as far back as the search allows.

    `covered_from` is the earliest moment from which EVERY fix PR merged up to now was read, and
    `_fix_covers` is the one test of a merge against it. Windows are read newest first, so a read
    that fails costs only the merges older than it; None means not even the newest one was read.
    """
    fetch = _fetch or _fetch_repo_fix_prs
    entry: dict[str, Any] = {
        "since": int(since_ts),
        "covered_from": None,
        "items": {},
        "reads": 0,
        "error": None,
    }
    windows: list[tuple[int, int | None]] = [(int(since_ts), None)]  # a stack, newest on top
    while windows:
        start, end = windows.pop()
        if entry["reads"] >= FIX_SEARCH_MAX_READS:
            entry["error"] = f"fix-PR search spent its {FIX_SEARCH_MAX_READS} reads"
            break
        arr, complete = fetch(repo, start, end)
        entry["reads"] += 1
        if arr is None:
            entry["error"] = "fix-PR search unavailable"
            break
        # A returned positive linked repair remains evidence even if pagination is incomplete.
        entry["items"].update({item.get("number"): item for item in arr if isinstance(item, dict)})
        if not complete:
            stop = now if end is None else end
            if stop - start <= FIX_SEARCH_MIN_SPLIT_S:
                entry["error"] = f"{FIX_SEARCH_CAP}+ fix PRs read as merged within {stop - start}s"
                break
            middle = (start + stop) // 2
            windows += [(start, middle), (middle, end)]  # the newer half is read first
            continue
        entry["covered_from"] = start
    return entry


def _fix_covers(entry: dict | None, merged_ts: int) -> bool:
    """Was every fix PR merged after `merged_ts` read? ONE test, for the verdict and the report."""
    covered_from = (entry or {}).get("covered_from")
    return covered_from is not None and covered_from <= merged_ts


def _repository_name_with_owner(
    where: dict | str | None,
    *,
    default_repo: str,
    name_without_owner: Literal["unread", "assume_default"] = "unread",
) -> str | None:
    """`owner/repo` from GitHub's repository ref.

    When only `name` is present with no `owner.login`, ``unread`` returns None (repair matching);
    ``assume_default`` returns ``default_repo`` (closing-issue refs on the run's own repo).
    """
    if where is None:
        return default_repo
    if isinstance(where, str):
        return where
    if not isinstance(where, dict):
        return default_repo
    if where.get("nameWithOwner"):
        return str(where["nameWithOwner"])
    name = where.get("name")
    login = (where.get("owner") or {}).get("login")
    if name:
        if login:
            return f"{login}/{name}"
        return default_repo if name_without_owner == "assume_default" else None
    return default_repo


def _closed_issues(pr: dict, repo: str) -> set[int]:
    """The issues this merged PR closes in its own repository (GitHub's closing references)."""
    refs = (pr.get("closingIssuesReferences") or {}) if isinstance(pr, dict) else {}
    nodes = refs.get("nodes") if isinstance(refs, dict) else refs
    found: set[int] = set()
    for node in nodes or []:
        if not isinstance(node, dict) or not isinstance(node.get("number"), int):
            continue
        # `gh pr view/list --json closingIssuesReferences` names the repository as
        # {name, owner: {login}}; GraphQL proper may give nameWithOwner. No repository: this one.
        # A name without an owner counts as this one too, as before.
        owner = (
            _repository_name_with_owner(
                node.get("repository"), default_repo=repo, name_without_owner="assume_default"
            )
            or repo
        )
        if owner.lower() == repo.lower():
            found.add(node["number"])
    return found


def _fix_closing_issues(item: dict, repo: str) -> set[int] | None:
    """Structured closing refs on a fix PR, or None when the search never returned them."""
    if not isinstance(item, dict):
        return set()
    if "closingIssuesReferences" not in item:
        return None
    return _closed_issues(item, repo)


def same_issue_closing_pr_count(repo: str, issue: int) -> int | None:
    """How many PRs close this issue (GitHub's closedByPullRequestsReferences); None if unread."""
    key = (repo.lower(), int(issue))
    if key not in _CLOSING_PR_COUNTS:
        answer = _run_json(
            [
                "gh",
                "issue",
                "view",
                str(issue),
                "-R",
                repo,
                "--json",
                "closedByPullRequestsReferences",
            ],
            timeout=60,
        )
        refs = answer.get("closedByPullRequestsReferences") if isinstance(answer, dict) else None
        _CLOSING_PR_COUNTS[key] = len(refs) if isinstance(refs, list) else None
    return _CLOSING_PR_COUNTS[key]


def same_issue_line_check(repo: str, merge_sha: str, repair_sha: str) -> bool | None:
    """Does the repair change lines the merge wrote? None when it cannot be judged here."""
    try:
        import adjudicator_live  # lazy: the check lives there once, beside the truth label

        clone = provision.canonical_path(repo)
        if not clone.exists():
            return None
        if not all(adjudicator_live._ensure_commit(clone, sha) for sha in (merge_sha, repair_sha)):
            return None
        return adjudicator_live.repair_touches_reviewed_lines(clone, merge_sha, repair_sha)[
            "visible"
        ]
    except (RuntimeError, OSError):
        return None


def _fix_gap(merged_ts: int, fixed_ts: int) -> str:
    """How long the change held before its repair merged, for a broke_later note.

    Until 2026-12-13 the note said "held Nd before that" with N counted from the merge to the
    sweep's verdict, so a fix opened two minutes after the merge read as a week of service.
    """
    return f"; it merged {_age_days(merged_ts, fixed_ts)}d after this change"


def _fix_followup_status(
    repo: str,
    pr_number: int,
    merged_ts: int,
    fix_cache: dict | None = None,
    _fix_fn=None,
    *,
    since_ts: int | None = None,
    until_ts: int | None = None,
    now: int | None = None,
    closing_issues: set[int] | None = None,
    merge_sha: str | None = None,
    _line_fn=None,
    _closing_prs_fn=None,
    review_cache: dict | None = None,
    _repair_pr_fn=None,
) -> tuple[bool | str | None, str, dict[str, Any] | None]:
    """Did a LATER merged fix PR STATE that it repairs this one? That is `broke_later`.

    A vocabulary match alone returns `STATED_REPAIR` with fix metadata; two offload readers must
    confirm a fault repair before the sweep records `broke_later` (issue #2011).

    A HIGH BAR, deliberately, and higher than the one escaped_defect_priority uses. That module
    ranks work on the loose signal — a fix commit touching the same file — which is decent
    evidence for ORDERING and poor evidence for TRAINING, because code is changed for many
    reasons and a fix on the same file may repair something this change never touched. This
    writes `outcomes.durability`, which the router learns from, so it demands a stated repair: a
    fix-titled PR merged AFTER it, a sentence of which names this PR and says it repairs, follows
    up, reverts or corrects it (`reference_relation`). A bare `#N` is not enough: until 2026-10-12
    it was, and 87 of the 129 naming pairs behind the live broke_later rows were siblings, rebase
    bases, coverage-round targets and "Related Issues/PRs" links. A fix PR that names this one
    without saying how answers UNSTATED_REFERENCE, which is unknown, so never durable.

    READ WHOLE, OR UNKNOWN. False means every fix PR merged after this merge was read and none
    named it. Anything less is None, and None is never durable.
    Until 2026-10-04 it was: an "additive" rule let an incomplete search fall through to the old
    verdict so that no row could be stranded pending, and a search cut at 200 best matches left
    the merge's own weeks unread for 436 durable rows. The stranding is now bounded in the sweep
    (RETRY_HORIZON_DAYS), so unknown can stay unknown without becoming a latch.

    `since_ts` is the oldest merge the caller will ask about in this repo, so ONE read covers them
    all (`fix_search_plan`); `fix_cache` holds that read for the run. `until_ts` bounds the fixes
    that count to those merged by then: a re-check asks what the verdict should have seen.
    """
    now = int(now or time.time())
    entry = fix_cache.get(repo) if fix_cache is not None else None
    if entry is None:
        start = merged_ts if since_ts is None else min(since_ts, merged_ts)
        entry = read_fix_window(repo, start, now=now, _fetch=_fix_fn)
        if fix_cache is not None:
            fix_cache[repo] = entry
    unstated: str | None = None
    same_issue_unknown: str | None = None
    line_fn = _line_fn or same_issue_line_check
    closing_prs_fn = _closing_prs_fn or same_issue_closing_pr_count
    for item in sorted(entry["items"].values(), key=lambda item: str(item.get("mergedAt") or "")):
        number = item.get("number")
        if number == pr_number:
            continue  # a change cannot be the follow-up that reports its own breakage
        later = _parse_gh_ts(item.get("mergedAt"))
        if later is None or later <= merged_ts:
            continue  # a fix that landed FIRST cannot be repairing this
        if until_ts is not None and later > until_ts:
            continue  # landed after the verdict this answer is about
        title = item.get("title") or ""
        relation, sentence = reference_relation(
            f"{title}\n\n{item.get('body') or ''}",
            pr_number,
            repo,  # the title is a sentence
        )
        if relation == REF_REPAIR:
            return (
                STATED_REPAIR,
                f'later fix PR #{number} states it repairs this change: "{_excerpt(sentence)}"'
                f"{_fix_gap(merged_ts, later)}",
                {
                    "number": int(number),
                    "title": title,
                    "body": item.get("body") or "",
                    "sentence": sentence,
                },
            )
        if not closing_issues or not merge_sha or later - merged_ts > SAME_ISSUE_REPAIR_WINDOW_S:
            pass
        else:
            fix_closes = _fix_closing_issues(item, repo)
            if fix_closes is None:
                if same_issue_unknown is None:
                    same_issue_unknown = (
                        f"later fix PR #{number} closing references could not be read"
                    )
            else:
                shared = sorted(closing_issues & fix_closes)
                opened = _parse_gh_ts(item.get("createdAt"))
                if shared and opened is not None and opened <= merged_ts:
                    shared = []  # opened before this merged: a parallel attempt, not its repair
                if shared and opened is None:
                    if same_issue_unknown is None:
                        same_issue_unknown = (
                            f"later fix PR #{number} closes the same issue #{shared[0]}; "
                            "when it was opened could not be read"
                        )
                    shared = []
                if shared:
                    counts = [closing_prs_fn(repo, issue) for issue in shared]
                    if any(count is None for count in counts):
                        if same_issue_unknown is None:
                            same_issue_unknown = (
                                f"later fix PR #{number} closes the same issue #{shared[0]}; "
                                "how many PRs close it could not be read"
                            )
                        shared = []
                    else:
                        # an epic's PRs are its steps: keep only issues few enough PRs close
                        shared = [
                            issue
                            for issue, count in zip(shared, counts)
                            if count is not None and count <= SAME_ISSUE_MAX_CLOSING_PRS
                        ]
                if shared:
                    repair_sha = (item.get("mergeCommit") or {}).get("oid")
                    if not repair_sha:
                        if same_issue_unknown is None:
                            same_issue_unknown = (
                                f"later fix PR #{number} closes the same issue #{shared[0]}; "
                                "its merge commit could not be read"
                            )
                    else:
                        touched = line_fn(repo, merge_sha, repair_sha)
                        if touched is True:
                            return (
                                True,
                                f"later fix PR #{number} closes the same issue #{shared[0]} and "
                                f"changes lines this change wrote{_fix_gap(merged_ts, later)}",
                                None,
                            )
                        if touched is None and same_issue_unknown is None:
                            same_issue_unknown = (
                                f"later fix PR #{number} closes the same issue #{shared[0]}; "
                                "whether it changes lines this change wrote could not be read here"
                            )
        if relation == REF_UNSTATED and unstated is None:
            unstated = (
                f"later fix PR #{number} mentions this change without stating a repair: "
                f'"{_excerpt(sentence)}"'
            )
    review_broke, review_note = _adversarial_review_followup_check(
        repo,
        pr_number,
        merged_ts,
        review_cache,
        until_ts=until_ts,
        now=now,
        _pr_fn=_repair_pr_fn,
    )
    if review_broke is True:
        return True, review_note, None
    if review_broke is None and review_note:
        return None, review_note, None
    if not _fix_covers(entry, merged_ts):
        reached = entry["covered_from"]
        return (
            None,
            (
                f"fix-PR search did not reach this merge ({entry['error'] or 'window starts later'}; "
                f"read whole back to {_search_ts(reached) if reached is not None else 'nothing'})"
            ),
            None,
        )
    if same_issue_unknown is not None:
        return None, same_issue_unknown, None  # unknown is never durable; the sweep retries it
    if unstated is not None:
        return UNSTATED_REFERENCE, unstated, None
    return (
        False,
        (
            "no later fix PR states it repairs this change "
            f"(read every fix PR merged since {_search_ts(entry['covered_from'])})"
        ),
        None,
    )


def _revert_pr_status(
    repo: str, pr_number: int, revert_cache: dict | None = None
) -> tuple[bool | None, str]:
    """Was `pr_number` reverted by a merged 'Revert ...' PR? Matches `pr_number` locally
    against the repo-wide revert search, cached per repo when `revert_cache` is supplied
    (the per-PR search otherwise hit the 30/min REST search limit on bulk sweeps)."""
    if revert_cache is not None and repo in revert_cache:
        arr, hit_limit = revert_cache[repo]
    else:
        arr, hit_limit = _fetch_repo_revert_prs(repo)
        if revert_cache is not None:
            # Cache even a failed search (arr is None): one search attempt per repo per run,
            # then fall back to the CORE-limited commit scan per PR rather than re-hitting search.
            revert_cache[repo] = (arr, hit_limit)
    if arr is None:
        return None, REVERT_SEARCH_FAILED
    for item in arr:
        title = item.get("title") or ""
        haystack = f"{title}\n{item.get('body') or ''}"
        if title.lower().startswith("revert") and _contains_ref(haystack, pr_number):
            return True, f"revert PR found: #{item.get('number')}"
    if hit_limit:
        return None, f"revert PR search hit limit {MAX_REVERT_PRS}"
    return False, "no revert PR found"


def _revert_commit_status(
    repo: str, base: str, merge_sha: str, merged_at: str
) -> tuple[bool | None, str]:
    # Bound the scan to a window AFTER the merge: a commit two months later is not "this merge failed",
    # and scanning every commit since an old merge always blows past MAX_BASE_COMMITS in active repos
    # (which forced every old merged PR to stay pending — the keepalive backfill exposed this).
    until_param = ""
    merged_ts = _parse_gh_ts(merged_at)
    if merged_ts is not None:
        until = _dt.datetime.fromtimestamp(
            merged_ts + REVERT_WINDOW_DAYS * SECONDS_PER_DAY, _dt.timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        until_param = f"&until={quote(until, safe='')}"
    path = (
        f"repos/{repo}/commits?sha={quote(base, safe='')}"
        f"&since={quote(merged_at, safe='')}{until_param}&per_page={MAX_BASE_COMMITS}"
    )
    _gh_throttle("core")  # gh api = CORE (5000/hr)
    arr = _run_json(["gh", "api", path])
    if not isinstance(arr, list):
        return None, BASE_SCAN_FAILED
    needle = f"This reverts commit {merge_sha}"
    for item in arr:
        msg = (item.get("commit") or {}).get("message") or ""
        if needle in msg:
            sha = item.get("sha") or "unknown"
            return True, f"revert commit found: {sha}"
    if len(arr) >= MAX_BASE_COMMITS:
        return None, f"base commit scan hit limit {MAX_BASE_COMMITS}"
    return False, "no base-branch revert commit found"


def _live_revert_status(pr: dict, revert_cache: dict | None = None) -> tuple[bool | None, str]:
    repo = pr.get("repo")
    pr_number = pr.get("number") or pr.get("pr_number")
    merge_sha = _merge_sha(pr)
    merged_at = pr.get("mergedAt")
    base = pr.get("baseRefName")

    if not repo:
        return None, "missing repo"

    pr_check: tuple[bool | None, str] = (None, "missing PR number")
    if pr_number is not None:
        pr_check = _revert_pr_status(repo, int(pr_number), revert_cache=revert_cache)
        if pr_check[0] is True:
            return pr_check

    # The commit scan needs the merge SHA, the merge time and the base branch, and it is only ever
    # a second opinion: a COMPLETED revert-PR search that found nothing answers on its own (below).
    # So what the scan lacks costs the scan alone. Until 2026-10-04 a missing SHA returned "unknown"
    # here before the search's answer was read.
    commit_check: tuple[bool | None, str]
    if not merge_sha:
        commit_check = (None, "missing merge commit SHA")
    elif not merged_at:
        commit_check = (None, "missing mergedAt")
    else:
        base = base or _default_branch(repo)
        if base:
            commit_check = _revert_commit_status(repo, base, merge_sha, merged_at)
        else:
            commit_check = (None, BASE_BRANCH_UNKNOWN)
    if commit_check[0] is True:
        return commit_check
    # No revert found. A completed "no revert PR" probe is sufficient in these PR-gated repos even when
    # the bounded commit scan was inconclusive (a high-churn window can still hit the page limit).
    if pr_check[0] is False or commit_check[0] is False:
        return False, "no revert PR or base-branch revert commit found"
    # Both notes travel, because whether a rerun can decide depends on both (UNANSWERED_REVERT_NOTES).
    return None, f"{pr_check[1]}; {commit_check[1]}"


def _normalize_revert_status(value) -> tuple[bool | None, str]:
    if isinstance(value, tuple) and len(value) == 2:
        return value
    if isinstance(value, dict):
        return value.get("reverted"), value.get("note") or value.get("reason") or "revert resolver"
    if value is True:
        return True, "revert resolver found revert"
    if value is False:
        return False, "revert resolver found no revert"
    return None, REVERT_RESOLVER_AMBIGUOUS


def _revert_drain(note: str) -> str | None:
    """DRAIN_RETRY when part of an undecided revert check went unanswered, else None (closed).
    The sweep retries it for RETRY_HORIZON_DAYS, then closes it as the None case is closed."""
    parts = {part.strip() for part in str(note or "").split(";")}
    return DRAIN_RETRY if parts & UNANSWERED_REVERT_NOTES else None


def _revert_status(
    pr: dict, _revert_fn=None, revert_cache: dict | None = None
) -> tuple[bool | None, str]:
    if _revert_fn:
        return _normalize_revert_status(_revert_fn(pr))
    if "reverted" in pr:
        return _normalize_revert_status(pr.get("reverted"))
    return _live_revert_status(pr, revert_cache=revert_cache)


# Paths that are pure agent bookkeeping: touching only these delivers nothing to the product.
# Evidence for the guard (2026-08-18): Counter_Risk#791 "[design-system] Adopt the shared light
# theme" was CLOSED by PR #792 "Agent belt for #791", whose entire diff was one 240-line
# `.agents/issue-791-ledger.yml`. Zero app files. The design-system kit stayed vendored and
# uncalled -- verbatim the failure the tracker existed to fix -- and the run recorded merged=1, so
# the learner would have counted it as a durable success.
#
# Deliberately NARROW. A ledger-only PR is not automatically a false completion: Pension-Data#644
# and learning-management-system#366 were also ledger-only, but sibling PRs delivered the real work,
# so the parent issue was genuinely done. The signal is only trustworthy for the specific run whose
# own merged PR delivered nothing, which is exactly what this classifier is scoped to.
BOOKKEEPING_PATH_RE = re.compile(r"^\.agents/", re.IGNORECASE)
_TEST_DOC_PATH_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|docs?)(?:/|$)|\.(?:md|rst)$|(?:^|/)test_[^/]+\.py$|_test\.py$",
    re.IGNORECASE,
)
_REVIEW_REPAIR_PR: dict[tuple[str, int], dict | None] = {}


def parse_review_followup_target(title: str) -> tuple[str, int] | None:
    """`(repo, pr_number)` from an adversarial review follow-up issue title, or None."""
    match = _REVIEW_FOLLOWUP_TITLE_RE.match((title or "").strip())
    if not match:
        return None
    try:
        repo, number = provision.parse_target(match.group("target"))
        if number is None:
            return None
        return repo, number
    except (TypeError, ValueError):
        return None


def delivered(pr: dict | None) -> bool | None:
    """Did this merged PR change anything outside agent bookkeeping?

    Returns True (delivered), False (bookkeeping only), or None (cannot tell).

    FAIL-SAFE DIRECTION: None and True both keep the existing durable path. Wrongly calling a real
    delivery "no delivery" would train a capable agent as incapable off a missing API field, which
    is worse than missing one false success -- so only a CONFIDENT, non-empty, all-bookkeeping file
    list downgrades anything.
    """
    if not isinstance(pr, dict) or "files" not in pr:
        return None
    files = pr.get("files")
    if not isinstance(files, list) or not files:
        return None  # no file list is unknown, never "delivered nothing"
    paths = []
    for entry in files:
        path = entry.get("path") if isinstance(entry, dict) else entry
        if path:
            paths.append(str(path))
    if not paths:
        return None
    return not all(BOOKKEEPING_PATH_RE.search(p) for p in paths)


def _note_reader_status(summary: dict, verdict: dict, *, bucket: str = "stated_repair") -> None:
    status = verdict.get("reader_status")
    if not status:
        return
    table = summary.setdefault(
        bucket,
        {"confirmed": 0, "rejected": 0, "split": 0, "waiting": 0},
    )
    if status in table:
        table[status] += 1


def _verdict_close_text(verdict: dict, *, suffix: str = "") -> str:
    """Prefer the verdict's full notes (includes stored reader answers) over a short reason."""
    text = str(verdict.get("notes") or verdict.get("reason") or "")
    if suffix:
        text = f"{text}; {suffix}" if text else suffix
    return text


def _stated_repair_reader_verdict(
    repo: str,
    pr: dict,
    fix_note: str,
    fix_ctx: dict[str, Any],
    revert_note: str,
    *,
    fix_search: str,
    _reader_fn=None,
    reader_judgments: dict | None = None,
    now: int,
    dry_run: bool = False,
) -> dict:
    """Turn a vocabulary stated repair into broke_later, a reader wait, or a non-training close."""
    earlier_number = int(pr.get("number") or 0)
    earlier_title = str(pr.get("title") or f"PR #{earlier_number}")
    reader = stated_repair_reader.resolve(
        repo,
        earlier_number,
        earlier_title,
        fix_ctx,
        _offload_fn=_reader_fn,
        judgments=reader_judgments,
        now=now,
        ask_readers=not dry_run,
    )
    if reader_judgments is not None and not dry_run:
        stated_repair_reader.save_judgments(reader_judgments)
    status = reader.get("status")
    reader_note = reader.get("note") or ""
    base = f"durability_sweep: {fix_note}; revert status: {revert_note}"
    if reader_note:
        base = f"{base}; {reader_note}"
    if status == "pending":
        pending = {
            "durability": None,
            "reason": f"awaiting stated-repair readers for fix PR #{fix_ctx['number']}",
            "drain": DRAIN_REPAIR_READER,
            "fix_search": fix_search,
            "reader_status": "waiting",
        }
        if reader_note:
            pending["notes"] = base
        return pending
    if status == "confirmed":
        return {
            "durability": "broke_later",
            "notes": base,
            "fix_search": fix_search,
            "reader_status": "confirmed",
        }
    failure_class = feedback.BROKE_LATER_NOT_REPAIRED
    return {
        "durability": None,
        "reason": f"stated-repair readers did not confirm a fault repair ({status})",
        "drain": None,
        "failure_class": failure_class,
        "fix_search": fix_search,
        "reader_status": status,
        "notes": base,
    }


def _repair_changes_product(pr: dict | None) -> bool | None:
    """Whether a merged repair PR changes something beyond tests, docs, and agent bookkeeping."""
    if not isinstance(pr, dict) or "files" not in pr:
        return None
    files = pr.get("files")
    if not isinstance(files, list) or not files:
        return None
    paths: list[str] = []
    for entry in files:
        path = entry.get("path") if isinstance(entry, dict) else entry
        if path:
            paths.append(str(path))
    if not paths:
        return None
    for path in paths:
        if BOOKKEEPING_PATH_RE.search(path) or _TEST_DOC_PATH_RE.search(path):
            continue
        return True
    return False


def _fetch_repo_review_followups(repo: str) -> tuple[list | None, bool]:
    """ONE search: adversarial review follow-up issues in `repo` (title prefix from FOLLOWUP_TITLE)."""
    _gh_throttle("search")
    arr = _run_json(
        [
            "gh",
            "issue",
            "list",
            "-R",
            repo,
            "--state",
            "all",
            "--search",
            f'"{_FOLLOWUP_TITLE_PREFIX.strip()}" in:title',
            "--json",
            "number,title,body,state,closedAt,closedByPullRequestsReferences",
            "--limit",
            str(REVIEW_FOLLOWUP_SEARCH_CAP),
        ],
        timeout=180,
    )
    if not isinstance(arr, list):
        return None, False
    return arr, len(arr) < REVIEW_FOLLOWUP_SEARCH_CAP


def read_review_followup_issues(repo: str, *, _fetch=None) -> dict:
    """Every adversarial review follow-up issue in `repo`, keyed by the merge each names."""
    fetch = _fetch or _fetch_repo_review_followups
    entry: dict[str, Any] = {
        "items": {},
        "by_merge": {},
        "reads": 0,
        "error": None,
        "complete": False,
    }
    rows, complete = fetch(repo)
    entry["reads"] = 1
    if rows is None:
        entry["error"] = "adversarial review follow-up search did not answer"
        return entry
    entry["complete"] = complete
    if not complete:
        entry["error"] = (
            f"adversarial review follow-up search hit limit ({REVIEW_FOLLOWUP_SEARCH_CAP})"
        )
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = row.get("title") or ""
        if not title.startswith(_FOLLOWUP_TITLE_PREFIX):
            continue
        parsed = parse_review_followup_target(title)
        if not parsed:
            continue
        target_repo, target_pr = parsed
        if target_repo.lower() != repo.lower():
            continue
        issue_num = row.get("number")
        if not isinstance(issue_num, int):
            continue
        entry["items"][issue_num] = row
        key = (target_repo.lower(), target_pr)
        entry["by_merge"].setdefault(key, []).append(issue_num)
    return entry


def _review_repair_pr(repo: str, number: int) -> dict | None:
    """The merged PR that closed a review follow-up, with files for the product-code check."""
    key = (repo.lower(), int(number))
    if key in _REVIEW_REPAIR_PR:
        return _REVIEW_REPAIR_PR[key]
    answer = _run_json(
        [
            "gh",
            "pr",
            "view",
            str(number),
            "-R",
            repo,
            "--json",
            "number,state,mergedAt,files",
        ],
        timeout=60,
    )
    pr = answer if isinstance(answer, dict) else None
    _REVIEW_REPAIR_PR[key] = pr
    return pr


def _adversarial_review_followup_check(
    repo: str,
    pr_number: int,
    merged_ts: int,
    review_cache: dict | None,
    *,
    until_ts: int | None = None,
    now: int | None = None,
    _pr_fn=None,
) -> tuple[bool | str | None, str]:
    """Did a filed adversarial review follow-up name this merge and close on a product-code repair?"""
    now = int(now or time.time())
    if not review_cache:
        return False, ""
    entry = review_cache.get(repo)
    if entry is None:
        return False, ""
    if entry.get("reads", 0) and not entry.get("items") and entry.get("error"):
        return None, str(entry["error"])
    if not entry.get("complete"):
        return None, entry.get("error") or "adversarial review follow-up search incomplete"
    issue_nums = (entry.get("by_merge") or {}).get((repo.lower(), int(pr_number)), [])
    if not issue_nums:
        return False, ""
    pr_fn = _pr_fn or _review_repair_pr
    unknown: str | None = None
    for issue_num in sorted(issue_nums):
        issue = entry["items"].get(issue_num)
        if not issue:
            continue
        state = (issue.get("state") or "").upper()
        if state == "OPEN":
            return None, f"{REVIEW_FOLLOWUP_NOTE} #{issue_num} still open"
        refs = issue.get("closedByPullRequestsReferences")
        if not isinstance(refs, list):
            unknown = f"{REVIEW_FOLLOWUP_NOTE} #{issue_num} closing PRs could not be read"
            continue
        repairs: list[tuple[int, int, dict]] = []
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            repair_num = ref.get("number")
            if not isinstance(repair_num, int):
                continue
            ref_repo = ref.get("repository")
            if isinstance(ref_repo, (dict, str)):
                owner = _repository_name_with_owner(ref_repo, default_repo=repo)
            else:
                owner = repo
            if owner is None:
                unknown = (
                    f"{REVIEW_FOLLOWUP_NOTE} #{issue_num}; "
                    f"repair PR #{repair_num} repository could not be read"
                )
                continue
            if str(owner).lower() != repo.lower():
                continue
            repair_pr = pr_fn(repo, repair_num)
            if not isinstance(repair_pr, dict):
                unknown = f"{REVIEW_FOLLOWUP_NOTE} #{issue_num}; repair PR #{repair_num} could not be read"
                continue
            if (repair_pr.get("state") or "").upper() != "MERGED":
                continue
            later = _parse_gh_ts(repair_pr.get("mergedAt"))
            if later is None:
                unknown = (
                    f"{REVIEW_FOLLOWUP_NOTE} #{issue_num}; "
                    f"repair PR #{repair_num} merge time could not be read"
                )
                continue
            if later <= merged_ts:
                continue
            if until_ts is not None and later > until_ts:
                continue
            repairs.append((later, repair_num, repair_pr))
        repairs.sort()
        for later, repair_num, repair_pr in repairs:
            product = _repair_changes_product(repair_pr)
            if product is True:
                return (
                    True,
                    f"{REVIEW_FOLLOWUP_NOTE} #{issue_num} closed by repair PR #{repair_num}"
                    f"{_fix_gap(merged_ts, later)}",
                )
            if product is None:
                unknown = (
                    f"{REVIEW_FOLLOWUP_NOTE} #{issue_num}; "
                    f"repair PR #{repair_num} file list could not be read"
                )
    if unknown is not None:
        return None, unknown
    return False, ""


def classify_durability(
    run: dict,
    pr: dict | None,
    *,
    grace_days: int = GRACE_DAYS,
    now: int | None = None,
    _revert_fn=None,
    revert_cache: dict | None = None,
    _fix_fn=None,
    fix_cache: dict | None = None,
    fix_since: dict | None = None,
    fix_until: int | None = None,
    _reader_fn=None,
    reader_judgments: dict | None = None,
    review_cache: dict | None = None,
    _repair_pr_fn=None,
    dry_run: bool = False,
) -> dict:
    """Pure-ish classifier. An undecided result (`durability` None) names its `drain`: what will
    decide it later (DRAINS), or None when nothing can, which the sweep closes as unjudgeable.
    Wherever the fix check ran, `fix_search` says whether its read reached this merge."""
    now = int(now or time.time())
    if not pr:
        return {"durability": None, "reason": "PR state unavailable", "drain": DRAIN_RETRY}

    repo, target_num = provision.parse_target(run["target"])
    pr = dict(pr)
    pr.setdefault("repo", repo)
    if run.get("mode") != "local":
        pr.setdefault("number", target_num)

    merged_at = pr.get("mergedAt")
    merged_ts = _parse_gh_ts(merged_at)
    if merged_ts is None:
        return {"durability": None, "reason": "missing or invalid mergedAt", "drain": None}

    age = _age_days(merged_ts, now)
    if now - merged_ts < grace_days * SECONDS_PER_DAY:
        return {
            "durability": None,
            "reason": f"merge age {age}d < grace {grace_days}d",
            "drain": DRAIN_GRACE,
            "drains_at": merged_ts + grace_days * SECONDS_PER_DAY,
        }

    state = (pr.get("state") or "").upper()
    if state == "OPEN":
        return {
            "durability": "reopened",
            "notes": f"durability_sweep: PR reopened after merge; merge age {age}d",
        }

    if state not in ("MERGED", "CLOSED"):
        return {
            "durability": None,
            "reason": f"ambiguous PR state {state or 'unknown'}",
            "drain": None,
        }

    reverted, revert_note = _revert_status(pr, _revert_fn=_revert_fn, revert_cache=revert_cache)
    if reverted is True:
        return {
            "durability": "reverted",
            "notes": f"durability_sweep: {revert_note}; merge age {age}d",
        }
    if delivered(pr) is False:
        paths = ", ".join(
            str(f.get("path") if isinstance(f, dict) else f) for f in (pr.get("files") or [])
        )[:160]
        return {
            "durability": "abandoned",
            "notes": (
                f"durability_sweep: merged but delivered nothing -- every changed path is "
                f"agent bookkeeping ({paths}); merge age {age}d"
            ),
        }

    # BROKE_LATER: merged, not reverted, delivered real work -- and then a later fix PR named it.
    # Checked here rather than earlier because a reverted or abandoned change is already
    # classified by a stronger signal, and re-labelling it would lose that.
    fix_repo = pr.get("repo") or repo
    broke, fix_note, fix_ctx = _fix_followup_status(
        fix_repo,
        int(pr.get("number") or target_num or 0),
        merged_ts,
        fix_cache=fix_cache,
        _fix_fn=_fix_fn,
        since_ts=(fix_since or {}).get(fix_repo),
        until_ts=fix_until,
        now=now,
        closing_issues=_closed_issues(pr, fix_repo),
        merge_sha=_merge_sha(pr),
        review_cache=review_cache,
        _repair_pr_fn=_repair_pr_fn,
    )
    fix_search = "uncovered" if broke is None else "covered"
    if broke == STATED_REPAIR and fix_ctx:
        return _stated_repair_reader_verdict(
            fix_repo,
            pr,
            fix_note,
            fix_ctx,
            revert_note,
            fix_search=fix_search,
            _reader_fn=_reader_fn,
            reader_judgments=reader_judgments,
            now=now,
            dry_run=dry_run,
        )
    if broke == UNSTATED_REFERENCE:
        # Named, never said how. No later read changes what a merged PR's text says, so nothing
        # will drain it: the sweep closes it as unjudgeable. Never durable, never broke_later.
        return {
            "durability": None,
            "reason": fix_note,
            "drain": None,
            "failure_class": feedback.BROKE_LATER_UNSTATED,
            "fix_search": fix_search,
            "unstated": True,
        }
    if broke is True:
        return {
            "durability": "broke_later",
            "notes": f"durability_sweep: {fix_note}; revert status: {revert_note}",
            "fix_search": fix_search,
        }
    if broke is None:
        # NEVER DURABLE ON AN UNREAD WINDOW. Until 2026-10-04 this fell through to durable. The
        # sweep keeps the row pending and closes it unchecked if no run reaches it in time.
        return {
            "durability": None,
            "reason": fix_note,
            "drain": DRAIN_FIX_SEARCH,
            "fix_search": fix_search,
        }
    # Uncertain reversion cannot erase an independently attributable failure above. Its exact
    # subtype may still be refined later, but it must never become a learning exclusion.
    if reverted is None:
        return {
            "durability": None,
            "reason": revert_note,
            "drain": _revert_drain(revert_note),
            "fix_search": fix_search,  # the read ran and covered this merge; the summary counts it
        }
    return {
        "durability": "durable",
        "notes": f"durability_sweep: held {age}d; {revert_note}; {fix_note}",
        "fix_search": fix_search,
    }


def _merged_ci_green(repo: str, sha: str, gh) -> bool:
    """Read the aggregate CI state on the merge commit, rather than the PR head."""
    owner, name = repo.split("/", 1)
    query = """query($owner:String!,$name:String!,$sha:GitObjectID!){
      repository(owner:$owner,name:$name){object(oid:$sha){... on Commit{
        oid statusCheckRollup{state}
      }}}
    }"""
    response, error = gh(
        [
            "gh",
            "api",
            "graphql",
            "-f",
            "query=" + query,
            "-f",
            "owner=" + owner,
            "-f",
            "name=" + name,
            "-f",
            "sha=" + sha,
        ]
    )
    if error or not isinstance(response, dict) or response.get("errors"):
        return False
    try:
        commit = response["data"]["repository"]["object"]
        return commit["oid"] == sha and commit["statusCheckRollup"]["state"] == "SUCCESS"
    except (KeyError, TypeError):
        return False


def _main_tip(repo: str, target: str, sha: str, spec: dict, failed_checks, gh) -> dict:
    """runtime_ac_gate.main_tip_check on the default branch's current tip, with the tip it read.

    Never raises: an unread tip is `unknown`, and `unknown` reopens as before (the check only ever
    removes a reopen, never adds one)."""
    import runtime_ac_gate

    if not failed_checks:
        return {
            "verdict": "unknown",
            "reason": "only command checks can be rerun on the tip",
        }
    head, error = gh(["gh", "api", f"repos/{repo}/commits/HEAD"])
    tip = head.get("sha") if isinstance(head, dict) else None
    if error or not isinstance(tip, str) or not re.fullmatch(r"[a-fA-F0-9]{40}", tip):
        return {
            "verdict": "unknown",
            "reason": f"main's tip unavailable: {error or 'no sha'}"[:200],
        }
    check = None
    try:
        with provision.temporary_exact_head_worktree(target, tip) as worktree:
            check = runtime_ac_gate.main_tip_check(spec, worktree, failed_checks)
    except Exception as exc:  # noqa: BLE001
        if check is None:
            check = {"verdict": "unknown", "reason": f"tool_error: {type(exc).__name__}"}
        else:
            # The check ran; only removing its checkout failed. Keep the verdict.
            check = {**check, "cleanup_error": str(exc)[:300]}
    return {**check, "sha": tip}


# subprocess.TimeoutExpired's own wording, which a receipt's transcript keeps as `str(exc)`: the
# runner's git fetch / worktree add / remove (60 s) and the recheck's pip install (120 s).
TIMEOUT_TRANSCRIPT = re.compile(r"timed out after \d+(?:\.\d+)? seconds")


def _timed_out(exc: BaseException | None) -> bool:
    """Whether a subprocess timeout caused this exception, anywhere in its chain."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, subprocess.TimeoutExpired):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def _post_merge_resource_error(exc: BaseException | None) -> OSError | None:
    """Find resource exhaustion, including a recheck error wrapped by worktree cleanup."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, OSError) and exc.errno in POST_MERGE_RESOURCE_ERRNOS:
            return exc
        seen.add(id(exc))
        exc = exc.__cause__
    return None


def timeout_rerun_due(result: dict, transcript: bytes) -> bool:
    """A runner-side `tool_error` a timeout caused, not yet re-run: re-run it once.

    2026-12-11: seven rechecks (Doc-Lineage#249/#252, Inv-Man-Intake#1161/#1162/#1165,
    Manager-Database#2019/#2021) were closed as `tool_error` because git timed out at 60 s under
    machine load, and eleven earlier ones because pip install timed out at 120 s. A timeout says
    nothing about the delivery or about the runner's ability to run it later, so one re-run under
    the same identity decides it; a second timeout (`timeout_rerun`) is terminal as before.
    """
    if result.get("result") != "UNRUNNABLE" or result.get("reason") != "tool_error":
        return False
    if result.get("timeout_rerun") is True:
        return False
    if result.get("timed_out") is True:
        return True
    return bool(TIMEOUT_TRANSCRIPT.search(transcript.decode("utf-8", "replace")))


def post_merge_queue(candidates: dict) -> list[tuple[tuple[str, int], float | None]]:
    """The recheck's candidates in the order its budget drains them: OLDEST delivery first.

    Each candidate is keyed by the earliest Brain run that delivered it (`runs.ts`), so a merge
    that has waited longest takes the next slot. Until 2026-12-14 the order was alphabetical by
    (repo, PR): with 12 slots a sweep and 539 owed, the first repositories in the alphabet took
    every slot and the last ones waited for as long as the first kept merging. A candidate whose
    runs carry no timestamp goes last, in (repo, PR) order, so a gap delays it and never drops it.
    Returns (key, delivered_ts) pairs; the timestamp of the first deferred one is the age the
    summary line prints, read from the same order the budget drains.
    """
    run_ids = {str(rid) for ids in candidates.values() for rid in ids}
    delivered: dict[str, float] = {}
    if run_ids:
        try:
            with feedback._conn() as c:
                for run_id, ts in c.execute("SELECT run_id, ts FROM runs WHERE ts IS NOT NULL"):
                    if str(run_id) in run_ids:
                        delivered[str(run_id)] = float(ts)
        except (sqlite3.Error, TypeError, ValueError):
            delivered = {}  # unordered is still drained: every candidate falls back to (repo, PR)
    queue = []
    for key in candidates:
        stamps = [delivered[str(rid)] for rid in candidates[key] if str(rid) in delivered]
        queue.append((key, min(stamps) if stamps else None))
    queue.sort(key=lambda item: (item[1] is None, item[1] or 0.0, item[0]))
    return queue


def _post_merge_rechecks(*, dry_run: bool, gh, now: int, spec_dir=None) -> dict:
    """Recheck known merged deliveries, including those already judged durable.

    Serialize this edge across sweeps. Persist execution before GitHub writes so
    an API failure retries delivery, never reruns the test. Remote markers cover
    a crash between posting a comment and committing its delivery receipt.
    """
    import backlog
    import runtime_ac_gate

    # `off` names why the recheck did not run. It is a different value from a run with nothing to
    # do, so "could not measure" and "measured zero" never print the same line (latched-gate rule 4).
    # Added only when they occur: `cleanup_errors` lists checkouts whose removal failed AFTER the
    # recheck produced its observation (the observation stands; the leftover is reported here,
    # never as the result), and `timeout_reruns` counts timed-out tool_errors re-run this sweep.
    summary: dict[str, Any] = {
        "rechecked": 0,
        "errors": [],
        "error_classes": {},
        "attempted": 0,
        "deferred": 0,
        "budget": 0,
        "off": None,
    }
    root = runtime_ac_gate.spec_path("", spec_dir=spec_dir).parent
    if dry_run:
        summary["off"] = "dry run"
    elif runtime_ac_gate.retired():
        summary["off"] = "runtime-ac-checks is retired"
    elif os.environ.get("ORCH_RUN_RUNTIME_AC") != "1":
        summary["off"] = "ORCH_RUN_RUNTIME_AC is not 1"
    elif not root.is_dir():
        summary["off"] = f"no spec dir {root}"
    if summary["off"]:
        return summary

    def record_error(target: str, exc: Exception) -> None:
        resource_error = _post_merge_resource_error(exc)
        detail = str(exc)
        if resource_error is not None and resource_error is not exc:
            detail += f" (caused by {resource_error})"
        summary["errors"].append(f"{target}: {detail}")
        key = post_merge_error_class(resource_error or exc)
        summary["error_classes"][key] = summary["error_classes"].get(key, 0) + 1

    def record_unbound(target: str, reason: str) -> None:
        # A spec the recheck refuses by design, never an error: its merged PR is not bound to the
        # issue a FAIL would reopen. The binding cannot change, so it is never retried as owed.
        summary.setdefault("unbound", {}).setdefault(reason, []).append(target)

    # One budget for disposable executions (shared with the ingest's shadow) and one reopen
    # decision per sweep, from the evidence the event plane holds when the sweep starts.
    budget = runtime_ac_gate.execution_budget(default=3)
    summary["budget"] = budget
    reopen = runtime_ac_gate.reopen_policy(os.environ, runtime_ac_gate.post_merge_summary())
    candidates = post_merge_candidates()
    record_before = _load_post_merge_unbound(now)
    unbound_record = dict(record_before)
    for (repo, number), delivered_ts in post_merge_queue(candidates):
        if repo.lower() not in {r.lower() for r in backlog.SUPPORTED_REPOS}:
            continue
        target = f"{repo}#{number}"
        path = runtime_ac_gate.spec_path(target, spec_dir=root)
        # Older files retain the registry's repository casing.
        if not path.exists():
            full_repo = next(r for r in backlog.SUPPORTED_REPOS if r.lower() == repo.lower())
            target = f"{full_repo}#{number}"
            path = runtime_ac_gate.spec_path(target, spec_dir=root)
        if not path.exists():
            continue
        summary["attempted"] += 1
        try:
            with (root / ".post-merge-recheck.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                spec = json.loads(path.read_text(encoding="utf-8"))
                verification = spec.get("verification", {})
                if verification.get("target", "").lower() != target.lower():
                    raise ValueError("spec target does not match merged PR")
                issue = str(verification.get("source_issue") or "")
                issue_repo, issue_number = provision.parse_target(issue)
                if issue_repo.lower() != repo.lower() or issue_number is None:
                    record_unbound(target, UNBOUND_NO_ISSUE)
                    continue
                if issue_number == number:
                    record_unbound(target, UNBOUND_SELF)  # a PR cannot close itself
                    continue
                known = unbound_record.get(target.lower())
                if (
                    known
                    and known["issue"] == issue.lower()
                    and now - known["checked_at"] < POST_MERGE_UNBOUND_RECHECK_S
                ):
                    # Read on an earlier sweep and refused; not asked of GitHub again until then.
                    record_unbound(target, UNBOUND_NOT_CLOSED)
                    summary["unbound_from_record"] = summary.get("unbound_from_record", 0) + 1
                    continue
                pr, error = gh(
                    [
                        "gh",
                        "pr",
                        "view",
                        str(number),
                        "--repo",
                        repo,
                        "--json",
                        "state,mergeCommit,closingIssuesReferences",
                    ]
                )
                if error or not isinstance(pr, dict):
                    raise RuntimeError(error or "merged PR unavailable")
                if pr.get("state") != "MERGED":
                    continue
                if issue_number not in {
                    r.get("number") for r in pr.get("closingIssuesReferences", [])
                }:
                    unbound_record[target.lower()] = {"issue": issue.lower(), "checked_at": now}
                    record_unbound(target, UNBOUND_NOT_CLOSED)
                    continue
                unbound_record.pop(target.lower(), None)
                sha = (pr.get("mergeCommit") or {}).get("oid", "")
                if not re.fullmatch(r"[a-fA-F0-9]{40}", sha):
                    raise ValueError("merge commit unavailable")
                identity = hashlib.sha256(f"{issue.lower()}@{sha}".encode()).hexdigest()
                event_id = f"event:post-merge-recheck:{identity}"
                with feedback._conn() as conn:
                    row = conn.execute(
                        "SELECT payload_json FROM completion_events WHERE event_id=?", (event_id,)
                    ).fetchone()
                result = None
                if row:
                    try:
                        payload = json.loads(row[0])
                        stored = payload.get("runtime_ac_post_merge")
                        if (
                            isinstance(stored, dict)
                            and stored.get("result") in {"PASS", "FAIL", "UNRUNNABLE"}
                            and stored.get("issue") == issue
                            and stored.get("merge_sha") == sha
                            and all(
                                type(stored.get(key)) is bool
                                for key in ("reopened", "commented", "delivery_complete")
                            )
                            and isinstance(stored.get("transcript_path"), str)
                            and re.fullmatch(r"[a-f0-9]{64}", stored.get("transcript_hash", ""))
                        ):
                            result = stored
                    except (ValueError, TypeError, AttributeError):
                        pass  # Invalid/rejected rows are not execution or delivery receipts.
                if result:
                    if result.get("pr") and result["pr"].lower() != target.lower():
                        raise RuntimeError("post-merge receipt belongs to a different PR")
                    # A database receipt is not proof that its artifact is still intact.
                    # Check before both the completion shortcut and partial-delivery retries.
                    transcript = root / f"post-merge-{identity}.txt"
                    if Path(result["transcript_path"]) != transcript or transcript.is_symlink():
                        raise RuntimeError("post-merge transcript is not the canonical artifact")
                    raw = transcript.read_bytes()
                    if hashlib.sha256(raw).hexdigest() != result["transcript_hash"]:
                        raise RuntimeError("post-merge transcript hash mismatch")
                if result and result.get("result") == "UNRUNNABLE" and "reason" not in result:
                    # Written before #641 (2026-10-16) named causes: one re-run under the same
                    # identity classifies it, within this sweep's budget like any recheck.
                    result = None
                timeout_rerun = result is not None and timeout_rerun_due(result, raw)
                if timeout_rerun:
                    result = None
                if result and result.get("delivery_complete"):
                    continue

                def persist():
                    feedback.record_completion_event(
                        f"runtime-ac-post-merge:{identity}",
                        event_type="verification",
                        phase="post_merge_recheck",
                        producer="runtime_ac_gate",
                        event_id=event_id,
                        status="completed",
                        payload={"runtime_ac_post_merge": result},
                    )

                resuming = result is not None
                if result is None:
                    if summary["rechecked"] >= budget:
                        # Owed a recheck; the next sweep's budget drains it.
                        summary["deferred"] += 1
                        if delivered_ts is not None and "oldest_deferred_ts" not in summary:
                            summary["oldest_deferred_ts"] = int(delivered_ts)
                        continue  # bound disposable executions per sweep, as ingest does
                    observation = None
                    cleanup_error = None
                    timed_out = False
                    try:
                        with provision.temporary_exact_head_worktree(target, sha) as worktree:
                            actual = subprocess.run(
                                ["git", "-C", str(worktree), "rev-parse", "HEAD"],
                                capture_output=True,
                                text=True,
                                check=False,
                            )
                            if actual.returncode or actual.stdout.strip() != sha:
                                raise RuntimeError("checkout does not match merge commit")
                            observation = runtime_ac_gate.recheck_merged(
                                spec,
                                worktree,
                                merge_ci_green=_merged_ci_green(repo, sha, gh),
                                propagate_errnos=POST_MERGE_RESOURCE_ERRNOS,
                            )
                    except Exception as exc:
                        exhausted = _post_merge_resource_error(exc) is not None
                        if observation is not None:
                            # The recheck finished; only removing its checkout failed (2026-12-11:
                            # `git worktree remove` timed out at 60 s four times and replaced the
                            # result). Keep the observation and report the leftover separately.
                            cleanup_error = str(exc)[:500]
                            summary.setdefault("cleanup_errors", []).append(
                                f"{target}: {cleanup_error}"
                            )
                            if exhausted:
                                record_error(target, exc)
                        elif exhausted:
                            # Leave the candidate unreceipted for the next sweep.
                            raise
                        else:
                            observation = {
                                "result": "UNRUNNABLE",
                                "reason": "tool_error",
                                "transcript": str(exc),
                            }
                            timed_out = _timed_out(exc)
                    if observation.get("reason") == "tool_error" and not timed_out:
                        timed_out = bool(TIMEOUT_TRANSCRIPT.search(observation["transcript"]))
                    result = {
                        "result": observation["result"],
                        "reason": observation.get("reason"),
                        # The failing nodes a later recheck compares against, so the same nodes
                        # never reopen one issue twice (`ci_disagrees`, repeat_failure).
                        "failing_nodes": observation.get("failing_nodes"),
                        "failed_checks": observation.get("failed_checks"),
                        "check_evidence": observation.get("check_evidence"),
                        "ci_disagrees": observation.get("ci_disagrees"),
                        "interpreter": observation.get("interpreter"),
                        "issue": issue,
                        "pr": target,
                        "merge_sha": sha,
                        "reopened": False,
                        "commented": False,
                        "delivery_complete": False,
                        "timed_out": timed_out,
                        # This execution is the one re-run a timed-out `tool_error` gets.
                        "timeout_rerun": timeout_rerun,
                    }
                    if cleanup_error:
                        result["cleanup_error"] = cleanup_error
                    if timeout_rerun:
                        summary["timeout_reruns"] = summary.get("timeout_reruns", 0) + 1
                    transcript = root / f"post-merge-{identity}.txt"
                    staged = transcript.with_suffix(".tmp")
                    with staged.open("w", encoding="utf-8") as stream:
                        stream.write(observation["transcript"])
                        stream.flush()
                        os.fsync(stream.fileno())
                    staged.replace(transcript)
                    directory = os.open(root, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                    result["transcript_path"] = str(transcript)
                    raw = transcript.read_bytes()
                    result["transcript_hash"] = hashlib.sha256(raw).hexdigest()
                    persist()
                    summary["rechecked"] += 1
                # ORCH-ANCHOR: post-merge-main-tip
                # A pending reopen may resume after main has advanced (PAEM#2570).
                if result["result"] == "FAIL" and not result["reopened"]:
                    result["pr"] = target  # the live PR read bound this receipt's merge SHA
                    failed_checks = result.get("failed_checks")
                    if resuming or not failed_checks:
                        failed_checks = (
                            runtime_ac_gate.failed_checks_from_transcript(raw) or failed_checks
                        )
                        result["failed_checks"] = failed_checks
                    result["main_tip"] = _main_tip(repo, target, sha, spec, failed_checks, gh)
                    persist()
                # FAIL is evidence about the delivery and is always commented. UNRUNNABLE is
                # commented when its cause is in the SPEC or the delivery (`manual_only`,
                # `hollow_break`, `tests_skipped`, or no recorded reason), which the fleet can act on. A runner
                # that skipped commands by configuration, threw, or could not launch the test says
                # nothing about the delivery, so it records the event and writes no comment: the
                # first three rechecks (2026-10-16) posted 4 KB JSON transcripts to fleet issues
                # naming the sweep's own switch as the issue's state.
                runner_side = (
                    result["result"] == "UNRUNNABLE"
                    and result.get("reason") in runtime_ac_gate.RUNNER_SIDE_UNRUNNABLE
                )
                comment_due = result["result"] in {"FAIL", "UNRUNNABLE"} and not runner_side
                if comment_due:
                    marker = f"runtime-AC post-merge {result['result']} on {sha}"
                    if not result.get("commented"):
                        comments, error = gh(
                            [
                                "gh",
                                "api",
                                f"repos/{repo}/issues/{issue_number}/comments",
                                "--paginate",
                                "--slurp",
                            ]
                        )
                        if error or not isinstance(comments, list):
                            raise RuntimeError(error or "issue comments unavailable")
                        flat = [
                            c
                            for page in comments
                            for c in (page if isinstance(page, list) else [page])
                        ]
                        if not any(str(c.get("body", "")).startswith(marker) for c in flat):
                            transcript = root / f"post-merge-{identity}.txt"
                            raw = transcript.read_bytes()
                            if hashlib.sha256(raw).hexdigest() != result.get("transcript_hash"):
                                raise RuntimeError("post-merge transcript hash mismatch")
                            text = raw.decode("utf-8")
                            if result.get("reason") == "manual_only":
                                body = (
                                    marker + " — the issue's acceptance criteria name no "
                                    "executable test, so no rail can re-run this delivery; a "
                                    "named test in the issue is what makes a post-merge recheck "
                                    "possible"
                                )
                            else:
                                body = marker
                                tip = result.get("main_tip") or {}
                                if tip.get("verdict") == "superseded":
                                    body += (
                                        " (superseded: the failing checks pass on main's tip "
                                        + str(tip.get("sha") or "")[:12]
                                        + ", so this does not reopen the issue)"
                                    )
                                if result.get("reason") == "ci_disagrees":
                                    body += (
                                        " (ci_disagrees, "
                                        + str(result.get("ci_disagrees") or "unknown")
                                        + ") — the merge's own CI is green, so this local "
                                        "failure does not reopen the issue"
                                    )
                                body += "\n\n```text\n" + text[:55000] + "\n```"
                                if len(text) > 55000:
                                    body += "\nFull transcript retained at " + str(transcript)
                            _, error = gh(
                                [
                                    "gh",
                                    "api",
                                    "-X",
                                    "POST",
                                    f"repos/{repo}/issues/{issue_number}/comments",
                                    "-f",
                                    "body=" + body,
                                ]
                            )
                            if error:
                                raise RuntimeError(error)
                        result["commented"] = True
                        persist()
                    superseded = (result.get("main_tip") or {}).get("verdict") == "superseded"
                    if result["result"] == "FAIL" and reopen["allowed"] and not superseded:
                        if not result.get("reopened"):
                            issue_state, error = gh(
                                ["gh", "api", f"repos/{repo}/issues/{issue_number}"]
                            )
                            if error or not isinstance(issue_state, dict):
                                raise RuntimeError(error or "source issue state unavailable")
                            if issue_state.get("state") == "open":
                                result["reopened"] = False
                                result["already_open"] = True
                            elif issue_state.get("state") == "closed":
                                _, error = gh(
                                    [
                                        "gh",
                                        "api",
                                        "-X",
                                        "PATCH",
                                        f"repos/{repo}/issues/{issue_number}",
                                        "-f",
                                        "state=open",
                                    ]
                                )
                                if error:
                                    raise RuntimeError(error)
                                result["reopened"] = True
                            else:
                                raise RuntimeError("source issue state unavailable")
                            persist()
                        if result.get("reopened"):
                            _, error = gh(
                                [
                                    "gh",
                                    "api",
                                    "-X",
                                    "POST",
                                    f"repos/{repo}/issues/{issue_number}/labels",
                                    "-f",
                                    "labels[]=runtime-ac:reopened",
                                ]
                            )
                            if error:
                                raise RuntimeError(error)
                result["delivery_complete"] = True
                persist()
        except Exception as exc:
            record_error(target, exc)
    _save_post_merge_unbound(unbound_record, record_before)
    return summary


def _post_merge_unbound_path() -> Path:
    return _retry_clocks_path().with_name(POST_MERGE_UNBOUND)


def _load_post_merge_unbound(now: int) -> dict[str, dict]:
    """target -> {issue, checked_at}: merged PRs whose source issue was NOT a closing reference.

    Absent or unreadable reads as empty, which only re-asks GitHub, as every sweep did before
    2026-12-14. Entries older than POST_MERGE_UNBOUND_FORGET_S are dropped here."""
    try:
        data = json.loads(_post_merge_unbound_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    kept = {}
    for target, entry in data.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("issue"), str):
            continue
        checked_at = entry.get("checked_at")
        if isinstance(checked_at, bool) or not isinstance(checked_at, (int, float)):
            continue
        if now - checked_at < POST_MERGE_UNBOUND_FORGET_S:
            kept[str(target)] = {"issue": entry["issue"], "checked_at": int(checked_at)}
    return kept


def _save_post_merge_unbound(state: dict[str, dict], previous: dict[str, dict]) -> None:
    if state == previous:
        return
    path = _post_merge_unbound_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    tmp.replace(path)


def post_merge_error_class(exc: BaseException) -> str:
    """The class a recheck error is counted under: its type, and the errno name for an OSError."""
    name = type(exc).__name__
    code = getattr(exc, "errno", None) if isinstance(exc, OSError) else None
    if isinstance(code, int) and code in _errno.errorcode:
        return f"{name}/{_errno.errorcode[code]}"
    return name


def post_merge_alarm(post_merge: dict) -> str | None:
    """Why this run's post-merge recheck must fail the sweep, or None.

    A resource-exhaustion errno fails it at any count; other clearable errors fail it past
    POST_MERGE_ERROR_SHARE of the attempted candidates. ValueError (a spec or binding defect) never
    counts: no rerun clears it. The bound is recomputed from each run's own counts and nothing is
    stored, so the first run under it clears it."""
    classes = post_merge.get("error_classes") or {}
    exhausted = {
        key: n
        for key, n in classes.items()
        if key.partition("/")[2] in {_errno.errorcode[code] for code in POST_MERGE_RESOURCE_ERRNOS}
    }
    if exhausted:
        named = ", ".join(f"{key} {n}" for key, n in sorted(exhausted.items()))
        return f"post-merge recheck hit resource exhaustion ({named})"
    clearable = sum(n for key, n in classes.items() if key != "ValueError")
    attempted = post_merge.get("attempted", 0)
    if clearable >= POST_MERGE_ERROR_MIN and clearable > POST_MERGE_ERROR_SHARE * attempted:
        return (
            f"post-merge recheck errors {clearable} of {attempted} attempted exceed "
            f"{POST_MERGE_ERROR_SHARE:.0%}"
        )
    return None


def post_merge_drain(post_merge: dict) -> str:
    """What drains `deferred`, beside it (latched-gate runtime rule): the drainable count, the
    sweeps that take at the budget this sweep enforced, and how long the oldest has waited.

    The budget printed is the one the gate compared against (`summary["budget"]`), never a second
    reading of the flag, so the estimate cannot drift from the drain. A budget of 0 drains
    nothing, and the segment says `drainable 0` rather than an estimate no sweep will meet. The
    estimate counts no new arrivals, so it is the floor of the wait, not a promise.
    """
    deferred = int(post_merge.get("deferred") or 0)
    if not deferred:
        return ""
    budget = int(post_merge.get("budget") or 0)
    if budget <= 0:
        return " (drainable 0: budget 0 runs no recheck)"
    text = f" (drainable {deferred} at {budget} a sweep, {-(-deferred // budget)} sweeps"
    oldest = post_merge.get("oldest_deferred_ts")
    if isinstance(oldest, int):
        when = _dt.datetime.fromtimestamp(oldest, _dt.timezone.utc).strftime("%Y-%m-%d")
        text += f"; oldest delivered {when}"
    return text + ")"


def post_merge_line(post_merge: dict) -> str:
    """The recheck's segment of the summary line: what it drained beside what still blocks."""
    if post_merge.get("off"):
        return f"post-merge recheck off ({post_merge['off']})"
    errors = len(post_merge.get("errors") or [])
    text = (
        f"post-merge rechecked {post_merge.get('rechecked', 0)} of budget "
        f"{post_merge.get('budget', 0)}, deferred {post_merge.get('deferred', 0)}"
        f"{post_merge_drain(post_merge)}, "
        f"errors {errors} of {post_merge.get('attempted', 0)} attempted"
    )
    classes = post_merge.get("error_classes") or {}
    if classes:
        ordered = sorted(classes.items(), key=lambda kv: (-kv[1], kv[0]))
        text += " (" + ", ".join(f"{key} {n}" for key, n in ordered) + ")"
    # Present only when they occurred: a checkout left behind after its observation was kept, and
    # timed-out tool_errors given their one re-run. Neither is an error of the recheck itself.
    unbound = post_merge.get("unbound") or {}
    if unbound:
        ordered = sorted(unbound.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        text += (
            f", unbound {sum(len(v) for v in unbound.values())} ("
            + ", ".join(f"{reason} {len(targets)}" for reason, targets in ordered)
            + ")"
        )
    if post_merge.get("cleanup_errors"):
        text += f", cleanup errors {len(post_merge['cleanup_errors'])}"
    if post_merge.get("timeout_reruns"):
        text += f", timeout reruns {post_merge['timeout_reruns']}"
    # Of those unbound, how many came from the record without a GitHub read this sweep.
    if post_merge.get("unbound_from_record"):
        text += (
            f", {post_merge['unbound_from_record']} unbound from record "
            f"(re-read after {POST_MERGE_UNBOUND_RECHECK_S // 86400} d)"
        )
    alarm = post_merge_alarm(post_merge)
    if alarm:
        text += f", FAILING: {alarm}"
    return text


def _injected_review_fetch(_review_fn, *, hermetic: bool):
    """Follow-up issue reads for an injected sweep must not fall through to live `gh`."""
    if _review_fn is not None:
        return _review_fn
    if hermetic:
        return lambda _repo: ([], True)
    return None


def sweep_durability(
    *,
    grace_days: int = GRACE_DAYS,
    dry_run: bool = False,
    _state_fn=None,
    _revert_fn=None,
    _now: int | None = None,
    _verifier_fetch_fn=None,
    _gh=None,
    _fix_fn=None,
    _review_fn=None,
    _repair_pr_fn=None,
    _spec_dir=None,
    _reader_fn=None,
) -> dict:
    """Judge every merged+pending outcome, close the ones that can never be judged, and say what
    will judge each one left pending.

    THE LATCH THIS REPLACED (2026-10-04). The sweep chose every merged pending row but could judge
    only a direct PR target: an issue target's merge commit was fetched by the issue number, the
    newest PR on a branch stood in for the merged one, and a role run has no repository target at
    all. Each run re-skipped the same rows and counted them in one `skipped` number with the rows
    merely waiting out the grace period, so 111 rows waited forever, 27 of them scored as successes
    meanwhile, and the summary read as "busy". Now every row ends one of three ways (judged,
    closed as unjudgeable, or pending with a named drain), and the summary prints the pending count
    beside the drainable one, so a stuck row reads as undrainable on the day it appears.

    Merges are found first and judged second, because the broke-later check reads each repo's fix
    PRs ONCE, from the oldest merge it will be asked about (`fix_search_plan`); `fix_search` in the
    summary counts the merges that read covered and the ones it did not.

    A row GitHub has not answered about waits in its drain (RETRY_HORIZON_CLOSE) for at most
    RETRY_HORIZON_DAYS from the first run that left it unanswered (`_wait_or_close`), and the line
    prints the date the next one closes. A row that is answered, closed or pending on a known date
    drops its clock, so a later miss starts a new one rather than inheriting an old one.
    """
    # Every class classify_durability() can return starts at ZERO here, so the summary always prints
    # them all — a class that never occurred reads as `0`, not as a missing key. And the increment
    # below tolerates a class this table has not learned, because the alternative was measured: the
    # sweep died with `KeyError: 'abandoned'` on every attempt from 2026-08-21 to 2026-09-14 — 71
    # consecutive failures, output discarded by the tick, every merged outcome since then left
    # `pending`, and the router's durability signal silently frozen. A new verdict must never be
    # able to switch the sweep off.
    summary: dict[str, Any] = {
        "checked": 0,
        **{verdict: 0 for verdict in VERDICTS},
        "judged": 0,
        feedback.DURABILITY_UNJUDGEABLE: 0,
        # Rows left pending. BLOCKING: each still scores as a provisional PASS.
        "skipped": 0,
        "drainable": 0,
        "undrainable": 0,
        "drains": {drain: 0 for drain in DRAINS},
        # The earliest date each dated drain will drain or close a row: next_grace_drain,
        # next_retry_close, next_fix_search_close.
        **{key: None for key, _words in DRAIN_DATES.values()},
        # Rows closed this run because GitHub had not answered their merge lookup or revert check
        # for RETRY_HORIZON_DAYS (counted in `unjudgeable` too).
        "retry_closed": 0,
        # Merges the broke-later check was asked about: read whole back to the merge (covered) or
        # not (uncovered, of which `closed` were closed unchecked this run), and what it took.
        # `unstated`: covered merges a fix PR named without stating a repair, closed unjudgeable.
        "fix_search": {
            "covered": 0,
            "uncovered": 0,
            "closed": 0,
            "unstated": 0,
            "reads": 0,
            "repos": {},
        },
        # Rows recorded `durable` on a cut-short read (TRUNCATED_FIX_READ), read again this run.
        "truncated": {
            "selected": 0,
            "broke_later": 0,
            "confirmed": 0,
            "closed": 0,
            "waiting": 0,
            "role_runs": 0,
            "stuck": 0,
        },
        # Rows recorded broke_later on a bare reference (BARE_REFERENCE_NOTE), judged again this run:
        # kept broke_later on a stated repair, or durable, relabelled, closed or waiting.
        "restated": {
            "selected": 0,
            "broke_later": 0,
            "durable": 0,
            "relabelled": 0,
            "closed": 0,
            "waiting": 0,
            "role_runs": 0,
            "stuck": 0,
        },
        # Durable rows judged before the same-issue rule, read once more under it (2026-12-12).
        "same_issue": {
            "selected": 0,
            "remaining": 0,
            "broke_later": 0,
            "confirmed": 0,
            "closed": 0,
            "waiting": 0,
            "role_runs": 0,
            "stuck": 0,
        },
        # Stated-repair reader labels this run confirmed, rejected, split, or left waiting.
        "stated_repair": {"confirmed": 0, "rejected": 0, "split": 0, "waiting": 0},
        # `broke_later` rows recorded before readers shipped, re-judged under them (2026-12-24).
        "reader_backfill": {
            "selected": 0,
            "remaining": 0,
            "confirmed": 0,
            "rejected": 0,
            "split": 0,
            "waiting": 0,
            "durable": 0,
            "closed": 0,
            "role_runs": 0,
            "stuck": 0,
            "deferred": 0,
            "deferred_on_hold": 0,
            "offloads_used": 0,
            "answered": 0,
            "unanswered": {},
        },
        "review_followup": {
            "selected": 0,
            "remaining": 0,
            "broke_later": 0,
            "confirmed": 0,
            "closed": 0,
            "waiting": 0,
            "unread": 0,
            "role_runs": 0,
            "stuck": 0,
            "reads": 0,
        },
        "lineage_resolved": 0,
        "skip_reasons": {},
        "details": [],
    }
    # Existing injected PR-state tests are offline; production and explicit verifier tests
    # refresh the verdict independently of durability's grace-period selection.
    if _state_fn is None or _verifier_fetch_fn is not None:
        summary.update(refresh_verifier_verdicts(dry_run=dry_run, _fetch_fn=_verifier_fetch_fn))
    hermetic = _state_fn is not None or _fix_fn is not None or _gh is not None
    if not hermetic and os.environ.get(REVIEW_FOLLOWUP_RECHECK_SWITCH, "1") != "0" and not dry_run:
        _rewind_review_followup_false_confirms(dry_run=dry_run)
    review_fetch = _injected_review_fetch(_review_fn, hermetic=hermetic)
    now = int(_now or time.time())
    summary["runtime_ac_post_merge"] = _post_merge_rechecks(
        dry_run=dry_run, gh=_gh or _gh_answer, now=now, spec_dir=_spec_dir
    )
    revert_cache: dict = {}  # repo -> cached revert search, so a bulk sweep does 1 search/repo
    fix_cache: dict = {}  # repo -> its one fix-PR read this run (read_fix_window)
    reader_judgments = stated_repair_reader.load_judgments()
    reader_budget = _ReaderOffloadBudget(
        max_offloads=READER_OFFLOADS_PER_RUN,
        wall_seconds=READER_WALL_SECONDS_PER_RUN,
    )
    gated_reader = _gated_reader_fn(_reader_fn, reader_budget)
    review_cache: dict = {}  # repo -> its one adversarial follow-up issue read this run
    clocks = _load_retry_clocks()  # run_id -> the first run that left the row unanswered
    clocks_before = dict(clocks)
    role_runs: list[dict] = []
    resolved: list[tuple[dict, dict]] = []
    for run in _pending_merged_runs():
        summary["checked"] += 1
        if _acting_runs(run["run_id"]):
            role_runs.append(run)  # judged after every acting run has had its chance, below
            continue
        found = _find(run, _state_fn=_state_fn, _gh=_gh, now=now)
        if found["status"] == "unanswered":
            _wait_or_close(summary, run, found["reason"], DRAIN_RETRY, clocks, now, dry_run)
            continue
        if found["status"] == CLOSURE_UNMERGED:
            _judge_unmerged_closure(summary, run, found["pr"], dry_run=dry_run)
            continue
        if found["status"] != "found":
            _close_unjudgeable(summary, run, found["reason"], dry_run=dry_run)
            continue
        resolved.append((run, found))
    # The owner's decision on rows judged `durable` on a cut-short read (2026-10-04): find each
    # one's merge again and read it over the window its own verdict covered, in the same reads.
    rechecks: list[tuple[dict, dict]] = []
    # The owner's decision on rows recorded broke_later on a bare reference (2026-10-12): judge each
    # again under the stated-repair rule, over the window its own verdict covered, in the same reads.
    restated: list[tuple[dict, dict]] = []
    same_issue: list[tuple[dict, dict]] = []
    reader_backfill: list[tuple[dict, dict]] = []
    review_followup: list[tuple[dict, dict]] = []
    same_issue_rows, summary["same_issue"]["remaining"] = _same_issue_backfill_runs()
    reader_rows, summary["reader_backfill"]["remaining"] = _reader_backfill_runs()
    review_rows, summary["review_followup"]["remaining"] = _review_followup_backfill_runs()
    for bucket, rows, found_rows, stuck_reason in (
        (
            "truncated",
            _truncated_durable_runs(),
            rechecks,
            "its acting runs carry no cut-short read; the note never propagated",
        ),
        (
            "restated",
            _bare_reference_runs(),
            restated,
            "its acting runs carry no bare-reference verdict; the note never propagated",
        ),
        (
            "same_issue",
            same_issue_rows,
            same_issue,
            "its acting runs were not re-read under the same-issue rule; the note never propagated",
        ),
        (
            "reader_backfill",
            reader_rows,
            reader_backfill,
            "its acting runs were not re-read by stated-repair readers; the note never propagated",
        ),
        (
            "review_followup",
            review_rows,
            review_followup,
            (
                "its acting runs were not re-read under the review-followup rule; "
                "the note never propagated"
            ),
        ),
    ):
        if rows and not dry_run:
            _snapshot_for_undo(rows)
        selected = {run["run_id"] for run in rows}
        for run in rows:
            summary[bucket]["selected"] += 1
            acting = _acting_runs(run["run_id"])
            if acting:
                # A role run's note is its acting run's, copied by propagation when that one is read.
                if any(acting_run in selected for acting_run, _durability in acting):
                    summary[bucket]["role_runs"] += 1
                else:
                    summary[bucket]["stuck"] += 1
                    summary["details"].append(
                        {
                            "run_id": run["run_id"],
                            "target": run["target"],
                            "action": "recheck-stuck",
                            "reason": stuck_reason,
                        }
                    )
                continue
            found = _find(run, _state_fn=_state_fn, _gh=_gh, now=now)
            if found["status"] == "unanswered":
                _recheck_unread(
                    summary, run, found["reason"], clocks, now=now, dry_run=dry_run, bucket=bucket
                )
            elif found["status"] != "found":
                summary[bucket]["closed"] += 1
                _close_unjudgeable(summary, run, found["reason"], dry_run=dry_run)
            else:
                found_rows.append((run, found))
    fix_since = fix_search_plan(
        (
            (
                found["pr"].get("repo") or provision.parse_target(run["target"])[0],
                _parse_gh_ts(found["pr"].get("mergedAt")),
            )
            for run, found in resolved
            + rechecks
            + restated
            + same_issue
            + reader_backfill
            + review_followup
        ),
        now=now,
        grace_days=grace_days,
    )
    for repo in fix_since:
        if repo not in review_cache:
            review_cache[repo] = read_review_followup_issues(repo, _fetch=review_fetch)
    summary["review_followup"]["reads"] = sum(
        int(entry.get("reads") or 0) for entry in review_cache.values()
    )
    for run, found in resolved:
        verdict = classify_durability(
            run,
            found["pr"],
            grace_days=grace_days,
            now=now,
            _revert_fn=_revert_fn,
            revert_cache=revert_cache,
            _fix_fn=_fix_fn,
            fix_cache=fix_cache,
            fix_since=fix_since,
            _reader_fn=gated_reader,
            reader_judgments=reader_judgments,
            review_cache=review_cache,
            _repair_pr_fn=_repair_pr_fn,
            dry_run=dry_run,
        )
        if verdict.get("fix_search") in ("covered", "uncovered"):
            summary["fix_search"][verdict["fix_search"]] += 1
        durability = verdict.get("durability")
        _note_reader_status(summary, verdict)
        if durability is None:
            if verdict.get("drain") in RETRY_HORIZON_CLOSE:
                # GitHub did not answer: the fix-PR read did not reach this merge, or the revert
                # check went unanswered. Pending, so the next run asks again, until the horizon.
                closed = _wait_or_close(
                    summary,
                    run,
                    verdict["reason"],
                    verdict["drain"],
                    clocks,
                    now,
                    dry_run,
                    pr_number=found["pr"].get("number"),
                    how=found["how"],
                )
                if (
                    not closed
                    and not dry_run
                    and verdict.get("drain") == DRAIN_REPAIR_READER
                    and verdict.get("notes")
                ):
                    # Only a row still pending takes the partial answers: a horizon close keeps
                    # its "unread since" text, and the note keeps the PR the row is about.
                    feedback.record_outcome(
                        run["run_id"],
                        notes=_keep_named_pr(
                            run,
                            verdict["notes"],
                            pr_number=found["pr"].get("number"),
                            how=found["how"],
                        ),
                    )
            elif verdict.get("drain") in DRAINS:
                _leave_pending(
                    summary, run, verdict["reason"], verdict["drain"], verdict.get("drains_at")
                )
            else:
                if verdict.get("unstated"):
                    summary["fix_search"]["unstated"] += 1
                _close_unjudgeable(
                    summary,
                    run,
                    _verdict_close_text(verdict),
                    dry_run=dry_run,
                    failure_class=verdict.get("failure_class") or feedback.UNJUDGEABLE_MERGE,
                    pr_number=found["pr"].get("number"),
                    how=found["how"],
                )
            continue

        summary[durability] = summary.get(durability, 0) + 1
        summary["judged"] += 1
        # The target does not name the PR this verdict is about, so the note does.
        notes = _keep_named_pr(
            run, verdict["notes"], pr_number=found["pr"].get("number"), how=found["how"]
        )
        detail = {
            "run_id": run["run_id"],
            "target": run["target"],
            "action": "patch",
            "durability": durability,
            "notes": notes,
        }
        if dry_run:
            detail["dry_run"] = True
        else:
            feedback.record_outcome(run["run_id"], durability=durability, notes=notes)
        summary["details"].append(detail)
    for run, found in same_issue:
        _recheck_same_issue(
            summary,
            run,
            found["pr"],
            fix_cache=fix_cache,
            fix_since=fix_since,
            clocks=clocks,
            now=now,
            _fix_fn=_fix_fn,
            review_cache=review_cache,
            _repair_pr_fn=_repair_pr_fn,
            dry_run=dry_run,
            how=found.get("how"),
        )
    for run, found in review_followup:
        _recheck_review_followup(
            summary,
            run,
            found["pr"],
            fix_cache=fix_cache,
            fix_since=fix_since,
            clocks=clocks,
            now=now,
            _fix_fn=_fix_fn,
            review_cache=review_cache,
            _repair_pr_fn=_repair_pr_fn,
            dry_run=dry_run,
            how=found.get("how"),
        )
    for run, found in rechecks:
        _recheck_truncated(
            summary,
            run,
            found["pr"],
            fix_cache=fix_cache,
            fix_since=fix_since,
            clocks=clocks,
            now=now,
            _fix_fn=_fix_fn,
            _reader_fn=gated_reader,
            reader_judgments=reader_judgments,
            review_cache=review_cache,
            _repair_pr_fn=_repair_pr_fn,
            dry_run=dry_run,
            how=found.get("how"),
        )
    for run, found in restated:
        _recheck_bare_reference(
            summary,
            run,
            found["pr"],
            grace_days=grace_days,
            revert_cache=revert_cache,
            fix_cache=fix_cache,
            fix_since=fix_since,
            clocks=clocks,
            now=now,
            _revert_fn=_revert_fn,
            _fix_fn=_fix_fn,
            _reader_fn=gated_reader,
            reader_judgments=reader_judgments,
            review_cache=review_cache,
            _repair_pr_fn=_repair_pr_fn,
            dry_run=dry_run,
            how=found.get("how"),
        )
    for run, found in reader_backfill:
        # Too few free readers for a verdict: wait here. Asking would start the row's 7-day clock,
        # and its end drops the row unread.
        short = stated_repair_reader.readers_short()
        if short or reader_budget.exhausted:
            summary["reader_backfill"]["deferred"] += 1
            summary["reader_backfill"]["deferred_on_hold"] += short
            continue
        _recheck_reader_backfill(
            summary,
            run,
            found["pr"],
            grace_days=grace_days,
            revert_cache=revert_cache,
            fix_cache=fix_cache,
            fix_since=fix_since,
            clocks=clocks,
            now=now,
            _revert_fn=_revert_fn,
            _fix_fn=_fix_fn,
            _reader_fn=gated_reader,
            reader_judgments=reader_judgments,
            review_cache=review_cache,
            _repair_pr_fn=_repair_pr_fn,
            dry_run=dry_run,
            how=found.get("how"),
        )
    summary["reader_backfill"]["offloads_used"] = reader_budget.offloads_used
    summary["reader_backfill"]["answered"] = reader_budget.answered
    summary["reader_backfill"]["unanswered"] = dict(reader_budget.unanswered)
    summary["reader_backfill"]["held"] = sorted(stated_repair_reader.held_readers())
    for run in role_runs:
        acting = _acting_runs(run["run_id"])
        if _current_durability(run["run_id"]) != "pending":
            summary["lineage_resolved"] += 1  # its acting run was judged above and it propagated
            summary["details"].append(
                {"run_id": run["run_id"], "target": run["target"], "action": "lineage"}
            )
            continue
        waiting = [acting_run for acting_run, durability in acting if durability == "pending"]
        if waiting:
            _leave_pending(summary, run, f"awaits its acting run {waiting[0]}", DRAIN_ACTING_RUN)
        else:
            # Every acting run is judged and the verdict never arrived: a propagation defect, not a
            # durability question. Reported, never patched here.
            judged = ", ".join(f"{acting_run}={durability}" for acting_run, durability in acting)
            _leave_pending(summary, run, f"acting runs judged ({judged}) did not propagate", None)
    summary["fix_search"]["reads"] = sum(entry["reads"] for entry in fix_cache.values())
    summary["fix_search"]["repos"] = {
        repo: _fix_read_summary(entry) for repo, entry in sorted(fix_cache.items())
    }
    if not dry_run:
        stated_repair_reader.save_judgments(reader_judgments)
        # A clock lives exactly as long as its row stays unanswered. A row judged, closed or left
        # pending on a known date (grace, its acting run) drops it, so its next miss starts a new
        # clock: one kept through grace would close the row on its first unanswered run after it.
        unanswered = {
            d["run_id"]
            for d in summary["details"]
            if d.get("action") == "recheck-wait"
            or (d.get("action") == "skip" and d.get("drain") in RETRY_HORIZON_CLOSE)
        }
        kept = {run_id: ts for run_id, ts in clocks.items() if run_id in unanswered}
        _save_retry_clocks(kept, clocks_before)
        # Counted again AFTER this run's writes, on every run: a cut-short re-read confirmed above
        # can make a row eligible even when none was selected. Until 2026-12-13 only the count
        # taken before the batch was reported, so the run that drained the backfill printed what
        # it had just read as "remaining", and "fully drained" was unreachable on the run that did
        # it. Off stays None (`_same_issue_backfill_runs`), never a drained 0.
        same = summary["same_issue"]
        same["remaining_before"] = same["remaining"]
        _rows, same["remaining"] = _same_issue_backfill_runs(limit=0)
        same["counted"] = "after"
        reader_bf = summary["reader_backfill"]
        reader_bf["remaining_before"] = reader_bf["remaining"]
        _rows, reader_bf["remaining"] = _reader_backfill_runs(limit=0)
        reader_bf["counted"] = "after"
        review = summary["review_followup"]
        review["remaining_before"] = review["remaining"]
        _rows, review["remaining"] = _review_followup_backfill_runs(limit=0)
        review["counted"] = "after"
    summary["line"] = summary_line(summary)
    return summary


def fix_search_plan(merges, *, now: int, grace_days: int = GRACE_DAYS) -> dict[str, int]:
    """repo -> the oldest merge past grace among `merges`, the (repo, merged_ts) about to be judged.

    Only a merge past grace reaches the fix check, so a read from the oldest of them reaches every
    merge the check will be asked about in that repo: ONE window per repo, never one per PR. The
    sweep and keepalive ingest both plan their reads here.
    """
    since: dict[str, int] = {}
    for repo, merged_ts in merges:
        if merged_ts is None or not repo or now - merged_ts < grace_days * SECONDS_PER_DAY:
            continue
        since[repo] = min(since.get(repo, merged_ts), merged_ts)
    return since


def _fix_read_summary(entry: dict) -> dict:
    covered_from = entry["covered_from"]
    return {
        "since": _search_ts(entry["since"]),
        "covered_from": _search_ts(covered_from) if covered_from is not None else None,
        "fix_prs": len(entry["items"]),
        "reads": entry["reads"],
        "error": entry["error"],
    }


# Under $ORCH_STATE_DIR: touched by `main` when a run's post-merge recheck was allowed to run
# (ORCH_RUN_RUNTIME_AC=1, not a dry run). orchestrate.sh's `_durability_recheck_owed` reads it.
RECHECK_STAMP = ".last-durability-recheck"


def _recheck_stamp_path() -> Path:
    state_dir = os.environ.get("ORCH_STATE_DIR") or Path.home() / ".codex" / "orchestrator"
    return Path(state_dir) / RECHECK_STAMP


def _retry_clocks_path() -> Path:
    state_dir = os.environ.get("ORCH_STATE_DIR") or Path.home() / ".codex" / "orchestrator"
    return Path(state_dir) / RETRY_CLOCKS


def _load_retry_clocks() -> dict[str, int]:
    """run_id -> the first run that left that row unanswered (RETRY_HORIZON_CLOSE's drains).

    Absent or unreadable reads as empty, which restarts every clock: a row is then retried LONGER,
    and still closes RETRY_HORIZON_DAYS later. Losing this file can never close a row early.
    """
    try:
        data = json.loads(_retry_clocks_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(run_id): int(ts)
        for run_id, ts in data.items()
        if isinstance(ts, (int, float)) and not isinstance(ts, bool)
    }


def _save_retry_clocks(state: dict[str, int], previous: dict[str, int]) -> None:
    if state == previous:
        return  # a run that moved no clock never touches the state directory
    path = _retry_clocks_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    tmp.replace(path)


def _find(run: dict, *, _state_fn=None, _gh=None, now: int) -> dict:
    """THE merge a row recorded (`find_merge`), or the injected PR state of an offline run."""
    if _state_fn is None:
        return find_merge(run, _gh=_gh, now=now)
    state = _state_fn(_state_lookup_target(run))
    if isinstance(state, dict):
        repo = provision.parse_target(run["target"])[0]
        unmerged = str(state.get("state") or "").upper() == "CLOSED" and not state.get("mergedAt")
        if unmerged and _closure_pr_target(run):
            return {"status": CLOSURE_UNMERGED, "pr": {**state, "repo": state.get("repo") or repo}}
        return _found(state, repo, "injected state")
    return _unanswered("PR state unavailable")


def _truncated_durable_runs() -> list[dict]:
    """Merged rows recorded `durable` on a fix-PR read cut short before their merge."""
    if os.environ.get(TRUNCATED_RECHECK_SWITCH, "1") == "0":
        return []
    return _merged_rows_noting("durable", TRUNCATED_FIX_READ)


def _bare_reference_runs() -> list[dict]:
    """Merged rows recorded `broke_later` because a later fix PR's text contained `#N`."""
    if os.environ.get(STATED_RECHECK_SWITCH, "1") == "0":
        return []
    return [
        row
        for row in _merged_rows_noting("broke_later", BARE_REFERENCE_NOTE)
        if BARE_REFERENCE_RE.search(row["notes"] or "")
    ]


def _reader_backfill_runs(
    limit: int = READER_BACKFILL_PER_RUN,
) -> tuple[list[dict], int | None]:
    """(`broke_later` rows written on a stated repair before readers shipped, newest first; left)."""
    if os.environ.get(READER_RECHECK_SWITCH, "1") == "0":
        return [], None
    readers = stated_repair_reader.READERS_NOTE
    where = (
        "FROM runs r JOIN outcomes o ON r.run_id=o.run_id "
        "WHERE o.merged=1 AND o.durability='broke_later' "
        "AND instr(COALESCE(o.notes,''), ?) > 0 "
        "AND instr(COALESCE(o.notes,''), ?) = 0 "
        "AND instr(COALESCE(o.notes,''), ?) = 0 "
        "AND instr(COALESCE(o.notes,''), ?) = 0 "
        # A role row takes its verdict from its acting run (feedback.record_outcome), so it must
        # not fill the batch ahead of the acting runs that would settle it.
        "AND NOT EXISTS (SELECT 1 FROM influence_edges e WHERE e.source_run_id=r.run_id "
        "AND e.influence_type='role' AND e.accepted=1)"
    )
    args = (STATED_REPAIR_NOTE, readers, STATED_REPAIR_REREAD, BARE_REFERENCE_NOTE)
    with feedback._conn() as c:
        remaining = c.execute(f"SELECT COUNT(*) {where}", args).fetchone()[0]
        rows = c.execute(
            "SELECT r.run_id, r.target, r.mode, r.pr_number, o.notes, r.agent, r.ts, "
            f"o.durability_checked_ts, o.durability, o.failure_class, r.task_type {where} "
            "ORDER BY o.durability_checked_ts DESC LIMIT ?",
            (*args, int(limit)),
        ).fetchall()
    return [_row_dict(row) for row in rows], int(remaining)


def _same_issue_backfill_runs(
    limit: int = SAME_ISSUE_BACKFILL_PER_RUN,
) -> tuple[list[dict], int | None]:
    """(up to `limit` durable rows judged before the same-issue rule, newest first; how many remain).

    How many remain is None when the re-read is switched off, never 0: off is not drained.

    Includes closer-core closure rows (`merged` stays NULL by design) that the sweep previously
    judged from a merged PR (`SWEEP_NOTE_PREFIX` + `JUDGED_PR_MARKER`), excluding pre-2026-12-10
    legacy closure rows that wrote `durable` as a record-time constant without a sweep.
    """
    if os.environ.get(SAME_ISSUE_RECHECK_SWITCH, "1") == "0":
        return [], None  # off, which is not "none remaining"
    where = (
        "FROM runs r JOIN outcomes o ON r.run_id=o.run_id "
        "WHERE ("
        "o.merged=1 "
        "OR (o.merged IS NULL AND r.task_type=? AND substr(r.run_id,1,?)=? "
        "AND substr(COALESCE(o.notes,''),1,?)=? AND instr(COALESCE(o.notes,''), ?) > 0)"
        ") "
        "AND o.durability='durable' AND o.durability_checked_ts < ? "
        "AND instr(COALESCE(o.notes,''), ?) = 0 "
        # A cut-short read belongs to the truncated re-check, which owns that verdict.
        "AND instr(COALESCE(o.notes,''), ?) = 0"
    )
    args = (
        CLOSURE_TASK_TYPE,
        len(CLOSURE_RUN_PREFIX),
        CLOSURE_RUN_PREFIX,
        len(SWEEP_NOTE_PREFIX),
        SWEEP_NOTE_PREFIX,
        JUDGED_PR_MARKER,
        SAME_ISSUE_RULE_FROM_TS,
        SAME_ISSUE_REREAD,
        TRUNCATED_FIX_READ,
    )
    with feedback._conn() as c:
        remaining = c.execute(f"SELECT COUNT(*) {where}", args).fetchone()[0]
        rows = c.execute(
            "SELECT r.run_id, r.target, r.mode, r.pr_number, o.notes, r.agent, r.ts, "
            f"o.durability_checked_ts, o.durability, o.failure_class, r.task_type {where} "
            "ORDER BY o.durability_checked_ts DESC LIMIT ?",
            (*args, int(limit)),
        ).fetchall()
    return [_row_dict(row) for row in rows], int(remaining)


def _review_followup_rewind_stamp_path() -> Path:
    state_dir = os.environ.get("ORCH_STATE_DIR") or Path.home() / ".codex" / "orchestrator"
    return Path(state_dir) / REVIEW_FOLLOWUP_REPO_COMPARE_REWIND


def _rewind_review_followup_false_confirms(*, dry_run: bool = False) -> int:
    """Drop the backfill stamp from durable rows the short-name compare falsely confirmed."""
    if _review_followup_rewind_stamp_path().exists():
        return 0
    with feedback._conn() as c:
        rows = c.execute(
            "SELECT run_id, notes FROM outcomes WHERE durability='durable' "
            "AND instr(COALESCE(notes,''), ?) > 0",
            (REVIEW_FOLLOWUP_REREAD,),
        ).fetchall()
    changed = 0
    for run_id, notes in rows:
        cleaned = REVIEW_FOLLOWUP_REREAD_RE.sub("", notes or "")
        cleaned = re.sub(r";\s*;", ";", cleaned).strip(" ;")
        if cleaned == (notes or "").strip():
            continue
        changed += 1
        if not dry_run:
            feedback.record_outcome(run_id, notes=cleaned)
    if changed and not dry_run:
        _review_followup_rewind_stamp_path().parent.mkdir(parents=True, exist_ok=True)
        _review_followup_rewind_stamp_path().write_text(str(int(time.time())))
    return changed


def _review_followup_backfill_stats(review: dict) -> str:
    return (
        f"re-read {review.get('selected', 0)} "
        f"(broke_later {review.get('broke_later', 0)}, confirmed {review.get('confirmed', 0)}, "
        f"closed {review.get('closed', 0)}, waiting {review.get('waiting', 0)}, "
        f"unread {review.get('unread', 0)}, role runs {review.get('role_runs', 0)}"
        + (f", STUCK {review['stuck']})" if review.get("stuck") else ")")
    )


def _review_followup_backfill_runs(
    limit: int = REVIEW_FOLLOWUP_BACKFILL_PER_RUN,
) -> tuple[list[dict], int | None]:
    """Durable rows judged before the review-followup rule, newest first; how many remain."""
    if os.environ.get(REVIEW_FOLLOWUP_RECHECK_SWITCH, "1") == "0":
        return [], None
    where = (
        "FROM runs r JOIN outcomes o ON r.run_id=o.run_id "
        "WHERE ("
        "o.merged=1 "
        "OR (o.merged IS NULL AND r.task_type=? AND substr(r.run_id,1,?)=? "
        "AND substr(COALESCE(o.notes,''),1,?)=? AND instr(COALESCE(o.notes,''), ?) > 0)"
        ") "
        "AND o.durability='durable' AND o.durability_checked_ts < ? "
        "AND instr(COALESCE(o.notes,''), ?) = 0 "
        "AND instr(COALESCE(o.notes,''), ?) = 0"
    )
    args = (
        CLOSURE_TASK_TYPE,
        len(CLOSURE_RUN_PREFIX),
        CLOSURE_RUN_PREFIX,
        len(SWEEP_NOTE_PREFIX),
        SWEEP_NOTE_PREFIX,
        JUDGED_PR_MARKER,
        REVIEW_FOLLOWUP_RULE_FROM_TS,
        REVIEW_FOLLOWUP_REREAD,
        TRUNCATED_FIX_READ,
    )
    with feedback._conn() as c:
        remaining = c.execute(f"SELECT COUNT(*) {where}", args).fetchone()[0]
        rows = c.execute(
            "SELECT r.run_id, r.target, r.mode, r.pr_number, o.notes, r.agent, r.ts, "
            f"o.durability_checked_ts, o.durability, o.failure_class, r.task_type {where} "
            "ORDER BY o.durability_checked_ts DESC LIMIT ?",
            (*args, int(limit)),
        ).fetchall()
    return [_row_dict(row) for row in rows], int(remaining)


def _row_dict(row: tuple) -> dict:
    (
        run_id,
        target,
        mode,
        pr_number,
        notes,
        agent,
        ts,
        checked_ts,
        durability,
        failure_class,
        task_type,
    ) = row
    return {
        "run_id": run_id,
        "target": target,
        "mode": mode,
        "pr_number": pr_number,
        "notes": notes,
        "agent": agent,
        "ts": ts,
        "recorded_ts": checked_ts,
        "judged_ts": checked_ts,
        "durability": durability,
        "failure_class": failure_class,
        "task_type": task_type,
    }


def _merged_rows_noting(durability: str, note: str) -> list[dict]:
    """Merged rows at `durability` whose notes carry `note`, oldest run first."""
    with feedback._conn() as c:
        rows = c.execute(
            "SELECT r.run_id, r.target, r.mode, r.pr_number, o.notes, r.agent, r.ts, "
            "o.durability_checked_ts, o.durability, o.failure_class "
            "FROM runs r JOIN outcomes o ON r.run_id=o.run_id "
            "WHERE o.merged=1 AND o.durability=? AND instr(COALESCE(o.notes,''), ?) > 0 "
            "ORDER BY r.ts ASC",
            (durability, note),
        ).fetchall()
    return [
        {
            "run_id": run_id,
            "target": target,
            "mode": mode,
            "pr_number": pr_number,
            "notes": notes,
            "agent": agent,
            "ts": ts,
            # The verdict's own moment. The re-check reads up to it, and since the verdict
            # overwrote the ingest time it is also the latest the recorded merge can have landed.
            "recorded_ts": checked_ts,
            "judged_ts": checked_ts,
            "durability": durability,
            "failure_class": failure_class,
        }
        for run_id, target, mode, pr_number, notes, agent, ts, checked_ts, durability, failure_class in rows
    ]


def _undo_path() -> Path:
    return _retry_clocks_path().with_name(TRUNCATED_RECHECK_UNDO)


def _snapshot_for_undo(rows: list[dict]) -> int:
    """Append each selected row's stored state before the re-check touches it, once per row."""
    path = _undo_path()
    try:
        seen = {
            json.loads(line).get("run_id") for line in path.read_text().splitlines() if line.strip()
        }
    except (OSError, ValueError, AttributeError):
        seen = set()  # unreadable: snapshot again; the restore keeps each row's FIRST entry
    fresh = [row for row in rows if row["run_id"] not in seen]
    if fresh:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as log:
            for row in fresh:
                entry = {
                    key: row[key] for key in ("run_id", "durability", "failure_class", "notes")
                }
                log.write(json.dumps({**entry, "durability_checked_ts": row["judged_ts"]}) + "\n")
    return len(fresh)


def undo_truncated_recheck() -> dict:
    """Restore every row the re-check touched to the state snapshotted before it did."""
    path = _undo_path()
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return {"restored": 0, "reason": f"no undo log at {path}"}
    first: dict[str, dict] = {}
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("run_id") and entry["run_id"] not in first:
            first[entry["run_id"]] = entry
    with feedback._conn() as c:
        for entry in first.values():
            c.execute(
                "UPDATE outcomes SET durability=?, failure_class=?, notes=?, "
                "durability_checked_ts=? WHERE run_id=?",
                (
                    entry.get("durability"),
                    entry.get("failure_class"),
                    entry.get("notes"),
                    entry.get("durability_checked_ts"),
                    entry["run_id"],
                ),
            )
    return {
        "restored": len(first),
        "log": str(path),
        "keep_it": f"export {TRUNCATED_RECHECK_SWITCH}=0, or the next sweep reads these rows again",
    }


def _recheck_unread(
    summary: dict,
    run: dict,
    reason: str,
    clocks: dict[str, int],
    *,
    now: int,
    dry_run: bool,
    bucket: str = "truncated",
    failure_class: str = feedback.BROKE_LATER_UNCHECKED,
    pr_number: int | None = None,
    how: str | None = None,
) -> None:
    """A re-check that got no answer waits on the same clock as an unread pending merge."""
    unread_since, closes_at = _retry_close_at(clocks, run["run_id"], now)
    if now < closes_at:
        summary[bucket]["waiting"] += 1
        summary["details"].append(
            {
                "run_id": run["run_id"],
                "target": run["target"],
                "action": "recheck-wait",
                "reason": reason,
            }
        )
        return
    summary[bucket]["closed"] += 1
    _close_unjudgeable(
        summary,
        run,
        f"{reason}; unread since {_search_ts(unread_since)}",
        dry_run=dry_run,
        failure_class=failure_class,
        pr_number=pr_number,
        how=how,
    )


def _recheck_truncated(
    summary: dict,
    run: dict,
    pr: dict,
    *,
    fix_cache: dict,
    fix_since: dict,
    clocks: dict[str, int],
    now: int,
    _fix_fn=None,
    _reader_fn=None,
    reader_judgments: dict | None = None,
    review_cache: dict | None = None,
    _repair_pr_fn=None,
    dry_run: bool,
    how: str | None = None,
) -> None:
    """Read a cut-short row again over the window its own verdict covered, and say so in place.

    A fix that named the merge by the verdict's moment makes it broke_later. None makes the verdict
    stand: only the note changes, without a new judgement time, and it no longer carries
    TRUNCATED_FIX_READ, which is what drains the population.
    """
    repo = pr.get("repo") or provision.parse_target(run["target"])[0]
    merged_ts = _parse_gh_ts(pr.get("mergedAt"))
    if not repo or merged_ts is None or pr.get("number") is None:
        summary["truncated"]["closed"] += 1
        _close_unjudgeable(
            summary, run, "the re-found merge has no merge time", dry_run=dry_run, how=how
        )
        return
    judged_ts = int(run["judged_ts"] or now)
    broke, fix_note, fix_ctx = _fix_followup_status(
        repo,
        int(pr["number"]),
        merged_ts,
        fix_cache=fix_cache,
        _fix_fn=_fix_fn,
        since_ts=fix_since.get(repo),
        until_ts=judged_ts,
        now=now,
        review_cache=review_cache,
        _repair_pr_fn=_repair_pr_fn,
    )
    number = int(pr["number"])
    if broke is None:
        _recheck_unread(
            summary, run, fix_note, clocks, now=now, dry_run=dry_run, pr_number=number, how=how
        )
        return
    if broke == UNSTATED_REFERENCE:
        summary["truncated"]["closed"] += 1
        _close_unjudgeable(
            summary,
            run,
            fix_note,
            dry_run=dry_run,
            failure_class=feedback.BROKE_LATER_UNSTATED,
            pr_number=number,
            how=how,
        )
        return
    if broke == STATED_REPAIR and fix_ctx:
        verdict = _stated_repair_reader_verdict(
            repo,
            pr,
            fix_note,
            fix_ctx,
            "revert status not re-checked on truncated re-read",
            fix_search="covered",
            _reader_fn=_reader_fn,
            reader_judgments=reader_judgments,
            now=now,
            dry_run=dry_run,
        )
        _note_reader_status(summary, verdict)
        reread = f"re-read {_search_ts(now)[:10]} up to this verdict; the first read was cut short"
        if verdict.get("durability") == "broke_later":
            summary["truncated"]["broke_later"] += 1
            notes = _keep_named_pr(run, f"{verdict['notes']}; {reread}", pr_number=number, how=how)
            if not dry_run:
                feedback.record_outcome(run["run_id"], durability="broke_later", notes=notes)
        elif verdict.get("drain") in RETRY_HORIZON_CLOSE:
            _recheck_unread(
                summary,
                run,
                verdict["reason"],
                clocks,
                now=now,
                dry_run=dry_run,
                bucket="truncated",
                failure_class=RETRY_HORIZON_CLOSE[verdict["drain"]][0],
                pr_number=number,
                how=how,
            )
            return
        else:
            summary["truncated"]["closed"] += 1
            _close_unjudgeable(
                summary,
                run,
                _verdict_close_text(verdict, suffix=reread),
                dry_run=dry_run,
                failure_class=verdict.get("failure_class") or feedback.UNJUDGEABLE_MERGE,
                pr_number=number,
                how=how,
            )
        return
    reread = f"re-read {_search_ts(now)[:10]} up to this verdict; the first read was cut short"
    detail: dict[str, Any] = {"run_id": run["run_id"], "target": run["target"], "action": "patch"}
    if broke is True:
        summary["truncated"]["broke_later"] += 1
        notes = _keep_named_pr(
            run, f"durability_sweep: {fix_note}; {reread}", pr_number=number, how=how
        )
        detail.update(durability="broke_later", notes=notes)
        if not dry_run:
            feedback.record_outcome(run["run_id"], durability="broke_later", notes=notes)
    else:
        summary["truncated"]["confirmed"] += 1
        notes = TRUNCATED_FIX_READ_RE.sub(f"{fix_note}; {reread}", run["notes"], count=1)
        detail.update(durability="durable", notes=notes)
        if not dry_run:
            feedback.record_outcome(run["run_id"], notes=notes)  # the verdict stands
    if dry_run:
        detail["dry_run"] = True
    summary["details"].append(detail)


def _recheck_same_issue(
    summary: dict,
    run: dict,
    pr: dict,
    *,
    fix_cache: dict,
    fix_since: dict,
    clocks: dict[str, int],
    now: int,
    _fix_fn=None,
    review_cache: dict | None = None,
    _repair_pr_fn=None,
    dry_run: bool,
    how: str | None = None,
) -> None:
    """Read a durable row once more under the same-issue rule, over the window its verdict covered.

    A same-issue repair makes it broke_later. Otherwise the verdict stands and only the note gains
    SAME_ISSUE_REREAD, which drains the population. An unread answer waits on the retry clock and
    then closes as unjudgeable, as for any unread fix window: unknown is never durable.
    """
    repo = pr.get("repo") or provision.parse_target(run["target"])[0]
    merged_ts = _parse_gh_ts(pr.get("mergedAt"))
    if not repo or merged_ts is None or pr.get("number") is None:
        summary["same_issue"]["closed"] += 1
        _close_unjudgeable(
            summary, run, "the re-found merge has no merge time", dry_run=dry_run, how=how
        )
        return
    judged_ts = int(run["judged_ts"] or now)
    broke, fix_note, _fix_ctx = _fix_followup_status(
        repo,
        int(pr["number"]),
        merged_ts,
        fix_cache=fix_cache,
        _fix_fn=_fix_fn,
        since_ts=fix_since.get(repo),
        until_ts=judged_ts,
        now=now,
        closing_issues=_closed_issues(pr, repo),
        merge_sha=_merge_sha(pr),
        review_cache=review_cache,
        _repair_pr_fn=_repair_pr_fn,
    )
    number = int(pr["number"])
    if broke is None:
        _recheck_unread(
            summary,
            run,
            fix_note,
            clocks,
            now=now,
            dry_run=dry_run,
            bucket="same_issue",
            pr_number=number,
            how=how,
        )
        return
    reread = f"{SAME_ISSUE_REREAD} {_search_ts(now)[:10]} up to this verdict"
    detail: dict[str, Any] = {"run_id": run["run_id"], "target": run["target"], "action": "patch"}
    if broke is True and SAME_ISSUE_NOTE in fix_note:
        summary["same_issue"]["broke_later"] += 1
        # The target does not name the PR this verdict is about, so the note keeps it.
        notes = _keep_named_pr(
            run, f"durability_sweep: {fix_note}; {reread}", pr_number=number, how=how
        )
        detail.update(durability="broke_later", notes=notes)
        if not dry_run:
            feedback.record_outcome(run["run_id"], durability="broke_later", notes=notes)
    else:
        # No same-issue repair. A stated or unstated reference belongs to the other re-checks
        # (truncated, bare-reference), which own those verdicts; this one leaves it standing.
        summary["same_issue"]["confirmed"] += 1
        notes = f"{run['notes'] or 'durability_sweep: durable'}; {reread}"
        detail.update(durability="durable", notes=notes)
        if not dry_run:
            feedback.record_outcome(run["run_id"], notes=notes)  # the verdict stands
    if dry_run:
        detail["dry_run"] = True
    summary["details"].append(detail)


def _recheck_review_followup(
    summary: dict,
    run: dict,
    pr: dict,
    *,
    fix_cache: dict,
    fix_since: dict,
    clocks: dict[str, int],
    now: int,
    _fix_fn=None,
    review_cache: dict | None = None,
    _repair_pr_fn=None,
    dry_run: bool,
    how: str | None = None,
) -> None:
    """Re-read a durable row under the adversarial review follow-up rule."""
    with feedback._conn() as c:
        fresh = c.execute(
            "SELECT durability, notes FROM outcomes WHERE run_id=?", (run["run_id"],)
        ).fetchone()
    if not fresh or (fresh[0] or "").lower() != "durable":
        return  # same-issue or an earlier pass already changed the verdict
    run = dict(run)
    run["notes"] = fresh[1]
    repo = pr.get("repo") or provision.parse_target(run["target"])[0]
    merged_ts = _parse_gh_ts(pr.get("mergedAt"))
    if not repo or merged_ts is None or pr.get("number") is None:
        summary["review_followup"]["closed"] += 1
        _close_unjudgeable(
            summary, run, "the re-found merge has no merge time", dry_run=dry_run, how=how
        )
        return
    broke, fix_note = _adversarial_review_followup_check(
        repo,
        int(pr["number"]),
        merged_ts,
        review_cache,
        until_ts=now,
        now=now,
        _pr_fn=_repair_pr_fn,
    )
    number = int(pr["number"])
    bucket = "review_followup"
    if broke is None:
        summary[bucket]["unread"] += 1
        _recheck_unread(
            summary,
            run,
            fix_note,
            clocks,
            now=now,
            dry_run=dry_run,
            bucket=bucket,
            pr_number=number,
            how=how,
        )
        return
    reread = f"{REVIEW_FOLLOWUP_REREAD} {_search_ts(now)[:10]} up to this verdict"
    detail: dict[str, Any] = {"run_id": run["run_id"], "target": run["target"], "action": "patch"}
    if broke is True and REVIEW_FOLLOWUP_NOTE in fix_note:
        summary[bucket]["broke_later"] += 1
        notes = _keep_named_pr(
            run, f"durability_sweep: {fix_note}; {reread}", pr_number=number, how=how
        )
        detail.update(durability="broke_later", notes=notes)
        if not dry_run:
            feedback.record_outcome(run["run_id"], durability="broke_later", notes=notes)
    else:
        summary[bucket]["confirmed"] += 1
        notes = f"{run['notes'] or 'durability_sweep: durable'}; {reread}"
        detail.update(durability="durable", notes=notes)
        if not dry_run:
            feedback.record_outcome(run["run_id"], notes=notes)
    if dry_run:
        detail["dry_run"] = True
    summary["details"].append(detail)


def _recheck_bare_reference(
    summary: dict,
    run: dict,
    pr: dict,
    *,
    grace_days: int,
    revert_cache: dict,
    fix_cache: dict,
    fix_since: dict,
    clocks: dict[str, int],
    now: int,
    _revert_fn=None,
    _fix_fn=None,
    _reader_fn=None,
    reader_judgments: dict | None = None,
    review_cache: dict | None = None,
    _repair_pr_fn=None,
    dry_run: bool,
    how: str | None = None,
) -> None:
    """Judge a bare-reference broke_later row again, by `classify_durability` itself, counting only
    the fix PRs merged by the verdict's own moment, and record what it says.

    A stated repair keeps it broke_later with the deciding sentence in the note. No stated repair
    lets the rest of the judgement speak (durable, or the revert check's answer). A fix PR that
    named it without saying how closes it unjudgeable (BROKE_LATER_UNSTATED). Unanswered waits on
    the retry clock. Every outcome writes a note without BARE_REFERENCE_NOTE, which drains the
    selection.
    """
    bucket = summary["restated"]
    verdict = classify_durability(
        run,
        pr,
        grace_days=grace_days,
        now=now,
        _revert_fn=_revert_fn,
        revert_cache=revert_cache,
        _fix_fn=_fix_fn,
        fix_cache=fix_cache,
        fix_since=fix_since,
        fix_until=int(run["judged_ts"] or now),
        _reader_fn=_reader_fn,
        reader_judgments=reader_judgments,
        review_cache=review_cache,
        _repair_pr_fn=_repair_pr_fn,
        dry_run=dry_run,
    )
    _note_reader_status(summary, verdict)
    durability = verdict.get("durability")
    reread = f"re-read {_search_ts(now)[:10]} under the stated-repair rule"
    number = pr.get("number")
    if durability is None:
        drain = verdict.get("drain")
        if drain in RETRY_HORIZON_CLOSE:
            _recheck_unread(
                summary,
                run,
                verdict["reason"],
                clocks,
                now=now,
                dry_run=dry_run,
                bucket="restated",
                failure_class=RETRY_HORIZON_CLOSE[drain][0],
                pr_number=number,
                how=how,
            )
            return
        bucket["closed"] += 1
        _close_unjudgeable(
            summary,
            run,
            _verdict_close_text(verdict, suffix=reread),
            dry_run=dry_run,
            failure_class=verdict.get("failure_class") or feedback.UNJUDGEABLE_MERGE,
            pr_number=number,
            how=how,
        )
        return
    if durability in ("broke_later", "durable"):
        bucket[durability] += 1
    else:
        bucket["relabelled"] += 1
    notes = _keep_named_pr(
        run,
        f"{verdict['notes']}; {reread}; was broke_later on a bare reference",
        pr_number=number,
        how=how,
    )
    detail: dict[str, Any] = {
        "run_id": run["run_id"],
        "target": run["target"],
        "action": "patch",
        "durability": durability,
        "notes": notes,
    }
    if dry_run:
        detail["dry_run"] = True
    else:
        feedback.record_outcome(run["run_id"], durability=durability, notes=notes)
    summary["details"].append(detail)


def _recheck_reader_backfill(
    summary: dict,
    run: dict,
    pr: dict,
    *,
    grace_days: int,
    revert_cache: dict,
    fix_cache: dict,
    fix_since: dict,
    clocks: dict[str, int],
    now: int,
    _revert_fn=None,
    _fix_fn=None,
    _reader_fn=None,
    reader_judgments: dict | None = None,
    review_cache: dict | None = None,
    _repair_pr_fn=None,
    dry_run: bool,
    how: str | None = None,
) -> None:
    """Re-judge a stated-repair `broke_later` row recorded before readers shipped."""
    bucket = summary["reader_backfill"]
    verdict = classify_durability(
        run,
        pr,
        grace_days=grace_days,
        now=now,
        _revert_fn=_revert_fn,
        revert_cache=revert_cache,
        _fix_fn=_fix_fn,
        fix_cache=fix_cache,
        fix_since=fix_since,
        fix_until=int(run["judged_ts"] or now),
        _reader_fn=_reader_fn,
        reader_judgments=reader_judgments,
        review_cache=review_cache,
        _repair_pr_fn=_repair_pr_fn,
        dry_run=dry_run,
    )
    _note_reader_status(summary, verdict)
    for key in ("confirmed", "rejected", "split"):
        if verdict.get("reader_status") == key:
            bucket[key] += 1
    durability = verdict.get("durability")
    reread = f"{STATED_REPAIR_REREAD} {_search_ts(now)[:10]} up to this verdict"
    number = pr.get("number")
    if durability is None:
        drain = verdict.get("drain")
        if drain in RETRY_HORIZON_CLOSE:
            _recheck_unread(
                summary,
                run,
                verdict["reason"],
                clocks,
                now=now,
                dry_run=dry_run,
                bucket="reader_backfill",
                failure_class=RETRY_HORIZON_CLOSE[drain][0],
                pr_number=number,
                how=how,
            )
            return
        bucket["closed"] += 1
        _close_unjudgeable(
            summary,
            run,
            _verdict_close_text(verdict, suffix=reread),
            dry_run=dry_run,
            failure_class=verdict.get("failure_class") or feedback.UNJUDGEABLE_MERGE,
            pr_number=number,
            how=how,
        )
        return
    if durability == "durable":
        bucket["durable"] += 1
    notes = _keep_named_pr(
        run,
        f"{verdict.get('notes') or run['notes']}; {reread}",
        pr_number=number,
        how=how,
    )
    detail: dict[str, Any] = {
        "run_id": run["run_id"],
        "target": run["target"],
        "action": "patch",
        "durability": durability,
        "notes": notes,
    }
    if dry_run:
        detail["dry_run"] = True
    else:
        feedback.record_outcome(
            run["run_id"],
            durability=durability,
            failure_class=verdict.get("failure_class"),
            notes=notes,
        )
    summary["details"].append(detail)


def _retry_close_at(clocks: dict[str, int], run_id: str, now: int) -> tuple[int, int]:
    """(since, closes_at) for a row GitHub has not answered about. Its clock starts at the first
    run that left it unanswered; RETRY_HORIZON_DAYS later the row closes. Every horizon close and
    every close date the summary prints is computed here, so the two cannot disagree."""
    since = clocks.setdefault(run_id, now)
    return since, since + RETRY_HORIZON_DAYS * SECONDS_PER_DAY


def _wait_or_close(
    summary: dict,
    run: dict,
    reason: str,
    drain: str,
    clocks: dict[str, int],
    now: int,
    dry_run: bool,
    *,
    pr_number: int | None = None,
    how: str | None = None,
) -> bool:
    """Leave a row GitHub has not answered about pending in `drain` until its horizon, then close it
    as unjudgeable with the class RETRY_HORIZON_CLOSE names for that drain. True when it closed."""
    since, closes_at = _retry_close_at(clocks, run["run_id"], now)
    if now < closes_at:
        _leave_pending(summary, run, reason, drain, closes_at)
        return False
    failure_class, waited = RETRY_HORIZON_CLOSE[drain]
    if drain == DRAIN_FIX_SEARCH:
        summary["fix_search"]["closed"] += 1
    else:
        summary["retry_closed"] += 1
    _close_unjudgeable(
        summary,
        run,
        f"{reason}; {waited} {_search_ts(since)}",
        dry_run=dry_run,
        failure_class=failure_class,
        pr_number=pr_number,
        how=how,
    )
    return True


def _leave_pending(
    summary: dict, run: dict, reason: str, drain: str | None, drains_at: int | None = None
) -> None:
    """Count a row left pending under the drain that will judge it, or as undrainable."""
    summary["skipped"] += 1
    key = re.sub(r"\d+", "N", str(reason))
    summary["skip_reasons"][key] = summary["skip_reasons"].get(key, 0) + 1
    if drain in DRAINS:
        summary["drainable"] += 1
        summary["drains"][drain] += 1
    else:
        summary["undrainable"] += 1
    if drains_at and drain in DRAIN_DATES:
        due = _dt.datetime.fromtimestamp(drains_at, _dt.timezone.utc).strftime("%Y-%m-%d")
        when = DRAIN_DATES[drain][0]
        summary[when] = min(filter(None, (summary[when], due)))
    summary["details"].append(
        {
            "run_id": run["run_id"],
            "target": run["target"],
            "action": "skip",
            "reason": reason,
            "drain": drain,
        }
    )


def _judge_unmerged_closure(summary: dict, run: dict, pr: dict, *, dry_run: bool) -> None:
    """A closer-core closure whose PR closed without merging delivered nothing: `abandoned`, judged
    here and scored (not excluded), exactly as an unmerged agent PR is."""
    summary["abandoned"] += 1
    summary["judged"] += 1
    notes = (
        f"durability_sweep: closure's PR #{pr.get('number')} closed without merging"
        f" (closed {pr.get('closedAt') or 'at an unknown time'}); the closure delivered nothing"
    )
    detail = {
        "run_id": run["run_id"],
        "target": run["target"],
        "action": "patch",
        "durability": "abandoned",
        "notes": notes,
    }
    if dry_run:
        detail["dry_run"] = True
    else:
        feedback.record_outcome(run["run_id"], durability="abandoned", notes=notes)
    summary["details"].append(detail)


def _close_unjudgeable(
    summary: dict,
    run: dict,
    reason: str,
    *,
    dry_run: bool,
    failure_class: str = feedback.UNJUDGEABLE_MERGE,
    pr_number: int | None = None,
    how: str | None = None,
) -> None:
    """Close a row whose merge can never be judged: terminal, excluded from learning, never FAIL.

    The note keeps the PR the row is about (`_keep_named_pr`): the one this close's lookup found,
    or else the one the row's previous note named."""
    summary[feedback.DURABILITY_UNJUDGEABLE] += 1
    notes = _keep_named_pr(
        run, f"durability_sweep: unjudgeable: {reason}", pr_number=pr_number, how=how
    )
    detail = {
        "run_id": run["run_id"],
        "target": run["target"],
        "action": "patch",
        "durability": feedback.DURABILITY_UNJUDGEABLE,
        "failure_class": failure_class,
        "notes": notes,
    }
    if dry_run:
        detail["dry_run"] = True
    else:
        feedback.record_outcome(
            run["run_id"],
            durability=feedback.DURABILITY_UNJUDGEABLE,
            failure_class=failure_class,
            notes=notes,
        )
    summary["details"].append(detail)


def summary_line(summary: dict) -> str:
    """One line with the blocking number beside the drainable one, and the drained state named."""
    verdicts = ", ".join(f"{verdict} {summary.get(verdict, 0)}" for verdict in VERDICTS)
    fix = summary["fix_search"]
    head = (
        f"durability_sweep: checked {summary['checked']}; judged {summary['judged']} ({verdicts}); "
        f"closed unjudgeable {summary[feedback.DURABILITY_UNJUDGEABLE]}"
    )
    if summary["retry_closed"]:
        head += f" ({summary['retry_closed']} unanswered for {RETRY_HORIZON_DAYS}d)"
    head += f"; fix search covered {fix['covered']}, uncovered {fix['uncovered']}"
    if fix["closed"]:
        head += f" ({fix['closed']} closed unchecked)"
    cut = summary["truncated"]
    if cut["selected"] == 0:
        head += "; truncated 0"
    else:
        head += (
            f"; truncated re-read {cut['selected']} (broke_later {cut['broke_later']}, "
            f"confirmed {cut['confirmed']}, closed {cut['closed']}, waiting {cut['waiting']}, "
            f"role runs {cut['role_runs']}" + (f", STUCK {cut['stuck']})" if cut["stuck"] else ")")
        )
    if fix["unstated"]:
        head += f" (named without a stated repair {fix['unstated']}, closed unjudgeable)"
    readers = summary.get("stated_repair") or {}
    head += (
        f"; stated-repair readers confirmed {readers.get('confirmed', 0)}, "
        f"rejected {readers.get('rejected', 0)}, split {readers.get('split', 0)}, "
        f"waiting {readers.get('waiting', 0)}"
    )
    backfill = summary.get("reader_backfill") or {}
    deferred = int(backfill.get("deferred") or 0)
    offloads_used = int(backfill.get("offloads_used") or 0)
    per_change = stated_repair_reader.READERS_NEEDED
    next_readable = (
        min(deferred, READER_OFFLOADS_PER_RUN // per_change) if deferred and per_change else 0
    )
    unanswered = Counter(backfill.get("unanswered") or {})
    why = "".join(f"; unanswered {times}x {reason}" for reason, times in unanswered.most_common(2))
    head += (
        f"; stated-repair reader offloads used {offloads_used}, "
        f"answered {int(backfill.get('answered') or 0)}{why}"
        + (f"; on a quota hold {', '.join(backfill['held'])}" if backfill.get("held") else "")
        + f", deferred {deferred}, next sweep up to {next_readable}"
    )
    if backfill.get("remaining") is None:
        head += f"; stated-repair backfill off ({READER_RECHECK_SWITCH}=0)"
    elif not backfill.get("remaining"):
        head += "; stated-repair backfill fully drained"
    elif backfill.get("selected"):
        head += (
            f"; stated-repair backfill {backfill['remaining']} remaining, "
            f"re-read {backfill['selected']} (confirmed {backfill.get('confirmed', 0)}, "
            f"rejected {backfill.get('rejected', 0)}, split {backfill.get('split', 0)}, "
            f"waiting {backfill.get('waiting', 0)}, durable {backfill.get('durable', 0)}, "
            f"closed {backfill.get('closed', 0)}"
            + (
                f", deferred {backfill['deferred'] - backfill.get('deferred_on_hold', 0)} "
                f"(reader offload budget) and {backfill.get('deferred_on_hold', 0)} "
                "(too few readers free)"
                if backfill.get("deferred")
                else ""
            )
            + ")"
        )
    fixed = summary["restated"]
    if fixed["selected"] == 0:
        head += "; bare-reference 0"
    else:
        head += (
            f"; bare-reference re-judged {fixed['selected']} (broke_later {fixed['broke_later']}, "
            f"durable {fixed['durable']}, relabelled {fixed['relabelled']}, "
            f"closed {fixed['closed']}, waiting {fixed['waiting']}, "
            f"role runs {fixed['role_runs']}"
            + (f", STUCK {fixed['stuck']})" if fixed["stuck"] else ")")
        )
    same = summary.get("same_issue") or {}
    if same.get("remaining") is None:
        # Off is not drained: one sentinel for both would print good news for a switched-off read.
        head += f"; same-issue backfill off ({SAME_ISSUE_RECHECK_SWITCH}=0)"
    elif not same["remaining"]:
        head += "; same-issue backfill fully drained"
    else:
        # Both numbers: what remains, and what this run read of it (the drain).
        head += (
            f"; same-issue backfill {same['remaining']} remaining "
            f"{'after' if same.get('counted') == 'after' else 'before'} this run, "
            f"re-read {same['selected']} "
            f"(broke_later {same['broke_later']}, confirmed {same['confirmed']}, "
            f"closed {same['closed']}, waiting {same['waiting']}, role runs {same['role_runs']}"
            + (f", STUCK {same['stuck']})" if same["stuck"] else ")")
        )
    if summary.get("runtime_ac_post_merge") is not None:
        head += "; " + post_merge_line(summary["runtime_ac_post_merge"])
    review = summary.get("review_followup") or {}
    if review.get("remaining") is None:
        head += f"; review-followup backfill off ({REVIEW_FOLLOWUP_RECHECK_SWITCH}=0)"
    elif not review.get("remaining"):
        head += (
            f"; review-followup backfill fully drained, {_review_followup_backfill_stats(review)}"
        )
    else:
        head += (
            f"; review-followup backfill {review['remaining']} remaining "
            f"{'after' if review.get('counted') == 'after' else 'before'} this run, "
            f"{_review_followup_backfill_stats(review)}"
        )
    pending = summary["skipped"]
    if pending == 0:
        return f"{head}; pending 0, fully drained"
    drains = ", ".join(f"{drain} {summary['drains'][drain]}" for drain in DRAINS)
    for key, words in DRAIN_DATES.values():
        if summary[key]:
            drains += f", {words} {summary[key]}"
    tail = f"{head}; pending {pending}, drainable {summary['drainable']} ({drains})"
    if summary["undrainable"]:
        stuck = next(d for d in summary["details"] if d.get("action") == "skip" and not d["drain"])
        return f"{tail}, UNDRAINABLE {summary['undrainable']} (first: {stuck['reason']})"
    return f"{tail}, undrainable 0"


def _iso_days_ago(now: int, days: int) -> str:
    dt = _dt.datetime.fromtimestamp(now - days * SECONDS_PER_DAY, _dt.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _selftest_live_revert_scan(now: int):
    """Exercise the live revert resolver without the injected `reverted` shortcut."""
    old = _iso_days_ago(now, 10)

    def classify_with_canned_gh(
        pr_number: int, merge_sha: str, pr_rows: list[dict], commit_rows: list[dict]
    ) -> tuple[dict, list[list[str]]]:
        calls = []
        real_run_json = globals()["_run_json"]

        def fake_run_json(args: list[str], *, timeout: int = 30):
            calls.append(args)
            if args[:3] == ["gh", "pr", "list"]:
                return pr_rows
            if args[:2] == ["gh", "api"]:
                return commit_rows
            raise AssertionError(f"unexpected gh call: {args}")

        globals()["_run_json"] = fake_run_json
        try:
            return (
                classify_durability(
                    {"target": f"o/r#{pr_number}", "mode": "remote"},
                    {
                        "state": "MERGED",
                        "number": pr_number,
                        "mergedAt": old,
                        "baseRefName": "main",
                        "mergeCommit": {"oid": merge_sha},
                    },
                    grace_days=GRACE_DAYS,
                    now=now,
                ),
                calls,
            )
        finally:
            globals()["_run_json"] = real_run_json

    full_page_without_revert = [
        {"sha": f"noise-{i}", "commit": {"message": f"ordinary commit {i}"}}
        for i in range(MAX_BASE_COMMITS)
    ]
    verdict, calls = classify_with_canned_gh(
        101,
        "merge-trust",
        [{"number": 900, "title": "Revert unrelated change", "body": "Refs #999"}],
        full_page_without_revert,
    )
    assert verdict["durability"] == "durable", verdict

    # ---- no-delivery guard: a merge that changed only agent bookkeeping is NOT a durable win ----
    # Modelled on the real case: Counter_Risk#791 closed by PR #792 whose entire diff was
    # `.agents/issue-791-ledger.yml`, so merged=1 would have trained as a success.
    _old = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=GRACE_DAYS + 5)
    _old_iso = _old.strftime("%Y-%m-%dT%H:%M:%SZ")
    _now_ts = int(time.time())

    def _verdict_for(files):
        pr = {
            "state": "MERGED",
            "number": 792,
            "mergedAt": _old_iso,
            "baseRefName": "main",
            "mergeCommit": {"oid": "deadbeef"},
        }
        if files is not None:
            pr["files"] = files
        return classify_durability(
            {"target": "o/r#792", "mode": "remote"},
            pr,
            grace_days=GRACE_DAYS,
            now=_now_ts,
            _revert_fn=lambda *a, **k: (False, "no revert found"),
            _fix_fn=lambda *_window: ([], True),  # every fix PR read, none names it
        )

    ledger_only = _verdict_for([{"path": ".agents/issue-791-ledger.yml"}])
    assert ledger_only["durability"] == "abandoned", ledger_only
    assert "delivered nothing" in ledger_only["notes"], ledger_only
    # It must count as a REGRESSION, never a success, for the capability learner.
    assert "abandoned" in feedback.CAPABILITY_REGRESSION_DURABILITY

    # Real work still resolves durable...
    assert _verdict_for([{"path": "dashboard/theme.py"}])["durability"] == "durable"
    # ...and so does a MIXED diff (a ledger entry alongside real work is normal).
    assert _verdict_for([{"path": ".agents/x.yml"}, {"path": "app.py"}])["durability"] == "durable"

    # FAIL-SAFE: unknowable delivery must never manufacture a failure.
    for unknown in (None, []):  # type: ignore[var-annotated]  # deliberate mixed-type probe
        got = _verdict_for(unknown)
        assert got["durability"] == "durable", (unknown, got)

    # DELIBERATE BREAK -> REVERT: widen the bookkeeping pattern to match everything and real work
    # gets wrongly condemned — proving the pattern is what keeps the guard honest.
    _saved_re = BOOKKEEPING_PATH_RE
    try:
        globals()["BOOKKEEPING_PATH_RE"] = re.compile(r".")
        broken = _verdict_for([{"path": "dashboard/theme.py"}])
        assert (
            broken["durability"] == "abandoned"
        ), "break did not change behaviour — test is vacuous"
    finally:
        globals()["BOOKKEEPING_PATH_RE"] = _saved_re
    assert (
        _verdict_for([{"path": "dashboard/theme.py"}])["durability"] == "durable"
    ), "revert did not restore the guard"

    commit_paths = [args[2] for args in calls if len(args) >= 3 and args[:2] == ["gh", "api"]]
    assert commit_paths, calls
    old_ts = _parse_gh_ts(old)
    assert old_ts is not None, old
    expected_until = _dt.datetime.fromtimestamp(
        old_ts + REVERT_WINDOW_DAYS * SECONDS_PER_DAY, _dt.timezone.utc
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    expected_until_param = f"&until={quote(expected_until, safe='')}"
    assert expected_until_param in commit_paths[0], commit_paths[0]

    verdict, _calls = classify_with_canned_gh(
        102,
        "merge-pr-reverted",
        [
            {
                "number": 901,
                "title": "Revert feature from orchestrator",
                "body": "Backs out the change from #102.",
            }
        ],
        [],
    )
    assert verdict["durability"] == "reverted", verdict

    verdict, _calls = classify_with_canned_gh(
        103,
        "merge-commit-reverted",
        [],
        [{"sha": "revert-sha", "commit": {"message": "This reverts commit merge-commit-reverted"}}],
    )
    assert verdict["durability"] == "reverted", verdict


def _selftest_revert_search_cached_per_repo(now: int):
    """A bulk sweep must issue ONE repo-wide revert SEARCH per repo, not one per PR
    (REST search = 30/min; the per-PR search hit a rate wall on the keepalive backfill)."""
    import shutil
    import tempfile

    saved_db = feedback.DB_PATH
    tmp = tempfile.mkdtemp(prefix="durability-sweep-cache-selftest-")
    feedback.DB_PATH = Path(tmp) / "t.db"
    old = _iso_days_ago(now, 10)
    nums = (11, 12, 13)
    try:
        for n in nums:
            rid = f"cache-{n}"
            feedback.record_run(
                rid, f"o/r#{n}", "implement", "codex", mode="remote", ts=now - 20 * SECONDS_PER_DAY
            )
            feedback.record_outcome(
                rid, adjudicated_verdict="PASS", merged=True, durability="pending"
            )
        # PR state withholds the 'reverted' key so classification takes the live search path.
        states = {
            f"o/r#{n}": {
                "state": "MERGED",
                "number": n,
                "mergedAt": old,
                "baseRefName": "main",
                "mergeCommit": {"oid": f"sha-{n}"},
            }
            for n in nums
        }
        search_calls = {"n": 0}
        real_run_json = globals()["_run_json"]

        def fake_run_json(args: list[str], *, timeout: int = 30):
            if args[:3] in (["gh", "pr", "list"], ["gh", "issue", "list"]) and "--search" in args:
                search_calls["n"] += 1
                if args[2] == "list" and args[1] == "pr":
                    return [{"number": 900, "title": "Revert an unrelated PR", "body": "Refs #999"}]
                return []
            if args[:2] == ["gh", "api"]:
                return []  # empty base-commit scan -> no revert commit (CORE-limited, per-PR)
            raise AssertionError(f"unexpected gh call: {args}")

        globals()["_run_json"] = fake_run_json
        try:
            res = sweep_durability(
                grace_days=GRACE_DAYS,
                _state_fn=lambda t: states.get(t),
                _now=now,
                # Hermetic sweeps stub follow-up reads; this case pins THREE repo-wide searches.
                _review_fn=_fetch_repo_review_followups,
            )
        finally:
            globals()["_run_json"] = real_run_json

        # THE INVARIANT IS PER-REPO, NOT A MAGIC NUMBER. Three PRs in one repo cost THREE
        # repo-wide searches — reverts, fix-titled PRs, and adversarial review follow-up issues —
        # because each is cached per repo and matched locally. Were any searched per PR this would
        # be 3 or 9, which is the regression this pins; the 30/min REST search limit matters.
        assert (
            search_calls["n"] == 3
        ), f"expected 3 repo-wide searches (revert + fix + review) for 3 PRs, got {search_calls['n']}"
        assert res["checked"] == 3 and res["durable"] == 3, res
    finally:
        feedback.DB_PATH = saved_db
        shutil.rmtree(tmp, ignore_errors=True)


def _selftest_broke_later(now: int):
    """A later fix PR that STATES it repairs this change is broke_later; anything weaker is not.

    The bar is explicit reference on purpose. escaped_defect_priority ranks on the loose signal
    (a fix touching the same file), which is fine for ordering work and wrong for training the
    router — so this asserts the loose case does NOT produce the label.
    """
    pr = {
        "repo": "o/r",
        "number": 10,
        "state": "MERGED",
        "mergedAt": _iso_days_ago(now, 30),
        "files": [{"path": "src/real.py"}],
    }
    run = {"target": "o/r#10", "mode": "remote"}

    def _no_revert(_pr, **_kw):
        return False, "no revert"

    # (a) a later fix PR naming this change -> broke_later
    def _fix_names_it(_repo, _since, _until=None):
        return [
            {
                "number": 11,
                "title": "fix(core): repair regression",
                "body": "Fixes the regression introduced in #10",
                "mergedAt": _iso_days_ago(now, 5),
            }
        ], True

    got = classify_durability(
        run,
        pr,
        now=now,
        _revert_fn=_no_revert,
        _fix_fn=_fix_names_it,
        fix_cache={},
        _reader_fn=lambda _a, _p: {"exit": 0, "output": '{"relation": "fault_repaired"}'},
    )
    assert got["durability"] == "broke_later", got
    assert "#11" in got["notes"], got

    # (b) a fix that does NOT name it -> durable, not broke_later. Same file is not enough.
    def _fix_unrelated(_repo, _since, _until=None):
        return [
            {
                "number": 12,
                "title": "fix(core): unrelated",
                "body": "no reference at all",
                "mergedAt": _iso_days_ago(now, 5),
            }
        ], True

    got = classify_durability(
        run, pr, now=now, _revert_fn=_no_revert, _fix_fn=_fix_unrelated, fix_cache={}
    )
    assert got["durability"] == "durable", got

    # (c) a fix that landed BEFORE the merge cannot be repairing it
    def _fix_earlier(_repo, _since, _until=None):
        return [
            {
                "number": 13,
                "title": "fix: earlier",
                "body": "Refs #10",
                "mergedAt": _iso_days_ago(now, 60),
            }
        ], True

    got = classify_durability(
        run, pr, now=now, _revert_fn=_no_revert, _fix_fn=_fix_earlier, fix_cache={}
    )
    assert got["durability"] == "durable", got

    # (d) a change cannot be the follow-up that reports its own breakage
    def _fix_is_self(_repo, _since, _until=None):
        return [
            {
                "number": 10,
                "title": "fix: itself",
                "body": "Refs #10",
                "mergedAt": _iso_days_ago(now, 5),
            }
        ], True

    got = classify_durability(
        run, pr, now=now, _revert_fn=_no_revert, _fix_fn=_fix_is_self, fix_cache={}
    )
    assert got["durability"] == "durable", got

    # (e) UNKNOWN IS NOT DURABLE. An unavailable search leaves the merge unread, so it waits under
    # DRAIN_FIX_SEARCH (the sweep bounds the wait); until 2026-10-04 it fell through to durable.
    def _fix_unavailable(_repo, _since, _until=None):
        return None, False

    got = classify_durability(
        run, pr, now=now, _revert_fn=_no_revert, _fix_fn=_fix_unavailable, fix_cache={}
    )
    assert got["durability"] is None and got["drain"] == DRAIN_FIX_SEARCH, got
    assert got["fix_search"] == "uncovered" and "unavailable" in got["reason"], got

    # (f) NAMED IS NOT REPAIRED (2026-10-12). A sibling that says it does not stack on this change
    # is not a repair of it; one that names it without saying how is unknown, never durable.
    def _fix_sibling(body):
        def fetch(_repo, _since, _until=None):
            return [
                {"number": 14, "title": "fix: x", "body": body, "mergedAt": _iso_days_ago(now, 5)}
            ], True

        return fetch

    got = classify_durability(
        run,
        pr,
        now=now,
        _revert_fn=_no_revert,
        _fix_fn=_fix_sibling("This branch is based on main and does not stack on #10."),
        fix_cache={},
    )
    assert got["durability"] == "durable", got
    got = classify_durability(
        run,
        pr,
        now=now,
        _revert_fn=_no_revert,
        _fix_fn=_fix_sibling("Preserve #10 when reconciling the branches."),
        fix_cache={},
    )
    assert got["durability"] is None and got["drain"] is None, got
    assert got["failure_class"] == feedback.BROKE_LATER_UNSTATED, got


def _selftest():
    import shutil
    import tempfile

    tmp = tempfile.mkdtemp(prefix="durability-sweep-selftest-")
    feedback.DB_PATH = Path(tmp) / "t.db"
    saved_state_dir = os.environ.get("ORCH_STATE_DIR")
    os.environ["ORCH_STATE_DIR"] = tmp  # the retry clocks, never the live ones
    now = int(time.time())
    old = _iso_days_ago(now, 10)
    young = _iso_days_ago(now, 2)

    try:
        assert (
            _repository_name_with_owner(
                {"name": "Orchestrator", "owner": {"login": "stranske"}}, default_repo="x/y"
            )
            == "stranske/Orchestrator"
        )
        assert _repository_name_with_owner({"name": "Orchestrator"}, default_repo="x/y") is None
        assert (
            _repository_name_with_owner(
                {"name": "Orchestrator"},
                default_repo="x/y",
                name_without_owner="assume_default",
            )
            == "x/y"
        )
        assert _closed_issues(
            {
                "closingIssuesReferences": [
                    {"number": 1, "repository": {"name": "r", "owner": {"login": "o"}}},
                    {"number": 2, "repository": {"name": "r"}},
                ]
            },
            "o/r",
        ) == {1, 2}

        repo_full = "stranske/Orchestrator"
        merge_ts = _parse_gh_ts(old)
        assert merge_ts is not None, old
        repair_pr = {
            "number": 2141,
            "state": "MERGED",
            "mergedAt": _iso_days_ago(now, 5),
            "files": [{"path": "src/durability_sweep.py"}],
        }
        followup_cache = {
            repo_full: {
                "complete": True,
                "items": {
                    2130: {
                        "number": 2130,
                        "state": "CLOSED",
                        "closedByPullRequestsReferences": [
                            {
                                "number": 2141,
                                "repository": {
                                    "name": "Orchestrator",
                                    "owner": {"login": "stranske"},
                                },
                            }
                        ],
                    }
                },
                "by_merge": {(repo_full.lower(), 2020): [2130]},
            }
        }
        broke, note = _adversarial_review_followup_check(
            repo_full,
            2020,
            merge_ts,
            followup_cache,
            _pr_fn=lambda _repo, num: repair_pr if num == 2141 else None,
        )
        assert broke is True and "#2141" in note, (broke, note)
        foreign_only = {
            repo_full: {
                **followup_cache[repo_full],
                "items": {
                    2130: {
                        **followup_cache[repo_full]["items"][2130],
                        "closedByPullRequestsReferences": [
                            {
                                "number": 2141,
                                "repository": {"nameWithOwner": "stranske/Workflows"},
                            }
                        ],
                    }
                },
            }
        }
        broke_foreign, note_foreign = _adversarial_review_followup_check(
            repo_full,
            2020,
            merge_ts,
            foreign_only,
            _pr_fn=lambda _repo, num: repair_pr if num == 2141 else None,
        )
        assert broke_foreign is False and note_foreign == "", (broke_foreign, note_foreign)

        cases = [
            (
                "clean",
                "o/r#1",
                {
                    "state": "MERGED",
                    "number": 1,
                    "mergedAt": old,
                    "baseRefName": "main",
                    "mergeCommit": {"oid": "aaa"},
                    "reverted": False,
                },
                "durable",
            ),
            (
                "revert",
                "o/r#2",
                {
                    "state": "MERGED",
                    "number": 2,
                    "mergedAt": old,
                    "baseRefName": "main",
                    "mergeCommit": {"oid": "bbb"},
                    "reverted": True,
                },
                "reverted",
            ),
            (
                "open",
                "o/r#3",
                {
                    "state": "OPEN",
                    "number": 3,
                    "mergedAt": old,
                    "baseRefName": "main",
                    "mergeCommit": {"oid": "ccc"},
                    "reverted": False,
                },
                "reopened",
            ),
            (
                "young",
                "o/r#4",
                {
                    "state": "MERGED",
                    "number": 4,
                    "mergedAt": young,
                    "baseRefName": "main",
                    "mergeCommit": {"oid": "ddd"},
                    "reverted": False,
                },
                "pending",
            ),
            (
                "ambiguous",
                "o/r#5",
                {
                    "state": "MERGED",
                    "number": 5,
                    "mergedAt": old,
                    "baseRefName": "main",
                    "mergeCommit": {"oid": "eee"},
                    "reverted": None,
                },
                "pending",
            ),
            # Merged, but every changed path is agent bookkeeping: `abandoned`. This class was
            # added to classify_durability() without a row in the sweep's summary table, and the
            # first real PR that matched it killed every sweep for 24 days (KeyError: 'abandoned').
            (
                "bookkeeping-only",
                "o/r#7",
                {
                    "state": "MERGED",
                    "number": 7,
                    "mergedAt": old,
                    "baseRefName": "main",
                    "mergeCommit": {"oid": "abc"},
                    "reverted": False,
                    "files": [{"path": ".agents/checkpoints/CHECKPOINT.md"}],
                },
                "abandoned",
            ),
        ]
        states = {}
        for run_id, target, state, _expected in cases:
            feedback.record_run(
                run_id, target, "implement", "codex", mode="remote", ts=now - 20 * SECONDS_PER_DAY
            )
            feedback.record_outcome(
                run_id, adjudicated_verdict="PASS", merged=True, durability="pending"
            )
            states[target] = state

        feedback.record_run(
            "explicit-pr-note",
            "o/r#9",
            "implement",
            "codex",
            mode="full",
            ts=now - 20 * SECONDS_PER_DAY,
        )
        feedback.record_outcome(
            "explicit-pr-note",
            adjudicated_verdict="PASS",
            merged=True,
            durability="pending",
            notes="local delegate completed through PR #10 merged by maintainer",
        )
        states["o/r#10"] = {
            "state": "MERGED",
            "number": 10,
            "mergedAt": old,
            "baseRefName": "main",
            "mergeCommit": {"oid": "fff"},
            "reverted": False,
        }

        res = sweep_durability(
            grace_days=GRACE_DAYS,
            _state_fn=lambda target: states.get(target),
            _now=now,
            _fix_fn=lambda *_window: ([], True),  # every fix PR read, none names a change here
            _review_fn=lambda _repo: ([], True),  # no adversarial follow-up issues in this fixture
        )
        assert res["checked"] == 7 and res["durable"] == 2 and res["reverted"] == 1, res
        assert res["reopened"] == 1 and res["skipped"] == 2, res
        assert res["abandoned"] == 1 and res["broke_later"] == 0, res

        with feedback._conn() as c:
            got = dict(c.execute("SELECT run_id, durability FROM outcomes").fetchall())
        for run_id, _target, _state, expected in cases:
            assert got[run_id] == expected, (run_id, got, expected)
        assert got["explicit-pr-note"] == "durable", got

        # THE RETRY HORIZON: the ambiguous revert check waits under DRAIN_RETRY from its first run,
        # and RETRY_HORIZON_DAYS later it is closed, so the sweep drains to zero.
        assert res["drains"][DRAIN_RETRY] == 1 and res["next_retry_close"] is not None, res
        later = sweep_durability(
            grace_days=GRACE_DAYS,
            _state_fn=lambda target: states.get(target),
            _now=now + RETRY_HORIZON_DAYS * SECONDS_PER_DAY,
            _fix_fn=lambda *_window: ([], True),
            _review_fn=lambda _repo: ([], True),
        )
        assert later["retry_closed"] == 1 and later["skipped"] == 0, later
        assert later["line"].endswith("pending 0, fully drained"), later["line"]
        with feedback._conn() as c:
            closed = c.execute(
                "SELECT durability, failure_class FROM outcomes WHERE run_id='ambiguous'"
            ).fetchone()
        assert tuple(closed) == (feedback.DURABILITY_UNJUDGEABLE, feedback.UNJUDGEABLE_MERGE)

        _selftest_live_revert_scan(now)
        _selftest_revert_search_cached_per_repo(now)
        _selftest_broke_later(now)

        print(
            "durability_sweep.py selftest: OK (old clean->durable, revert->reverted, "
            "open->reopened, young/ambiguous stay pending, ambiguous closes at the retry "
            "horizon, live revert scan covered, searches cached per repo not per PR, and "
            "broke_later only on a stated later repair)"
        )
    finally:
        if saved_state_dir is None:
            os.environ.pop("ORCH_STATE_DIR", None)
        else:
            os.environ["ORCH_STATE_DIR"] = saved_state_dir
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Sweep merged pending outcomes for durability.")
    parser.add_argument("--grace-days", type=int, default=GRACE_DAYS)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument(
        "--undo-truncated-recheck",
        action="store_true",
        help="restore every row the truncated-read re-check changed to its snapshot",
    )
    args = parser.parse_args(argv)

    if args.selftest:
        _selftest()
        return 0
    if args.undo_truncated_recheck:
        print(json.dumps(undo_truncated_recheck(), indent=2))
        return 0

    res = sweep_durability(grace_days=args.grace_days, dry_run=args.dry_run)
    print(res["line"], file=sys.stderr)
    print(json.dumps(res, indent=2, default=str))
    # Past the bound the run exits 1 AFTER every row is written, so the tick's `_mark_fail` retries
    # it in ORCH_CADENCE_RETRY_HOURS instead of a day and ALERTs at the third failure in a row.
    alarm = post_merge_alarm(res.get("runtime_ac_post_merge") or {})
    if alarm:
        print(f"durability_sweep: FAILING: {alarm}", file=sys.stderr)
        return 1
    # Only a run in which the recheck was allowed to run says so. The tick treats the sweep as due
    # again while this stamp is stale, so a hand run without the switch cannot stand in for it.
    if not args.dry_run and os.environ.get("ORCH_RUN_RUNTIME_AC") == "1":
        import runtime_ac_gate

        root = runtime_ac_gate.spec_path("").parent
        if not root.is_dir():
            print(f"durability_sweep: FAILING: no spec dir {root}", file=sys.stderr)
            return 1
        try:
            _recheck_stamp_path().touch()
        except OSError as exc:
            # Exit 1 so the tick backs off ORCH_CADENCE_RETRY_HOURS rather than re-running hourly.
            print(
                f"durability_sweep: FAILING: cannot write {RECHECK_STAMP}: {exc}", file=sys.stderr
            )
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
