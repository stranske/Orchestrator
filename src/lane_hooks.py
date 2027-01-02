#!/usr/bin/env python3
"""lane_hooks.py — capabilities offered at a lane's own decision points, compared, promoted within a cap.

WHY THIS EXISTS (owner, 2026-11-29). The rebuilt opener, closer and sync lanes are deterministic Python
with named decision points, and none of them consults the capability advisor: the old consult lived in
the retired Codex prompt lanes, where an agent could take or ignore an offer and was trusted to record
it (in September 46 of ~1,630 lane offers were judged useful). The capabilities that delivered were the
ones code called at a fixed moment. So the lanes call THIS module at a decision point, and the offer,
the split and the record no longer depend on an agent's judgment:

  offer(hook, target, ...)  -> the advisor's answer for surface `hook` (bindings, preconditions,
                              auto-declines, ranking), then a DETERMINISTIC arm per bound capability:
                              `invoke` or `hold`, from a hash of (hook, capability, target). The arm is
                              recorded at assignment (intention to treat) through the propensity log:
                              `invoke` as a trigger, `hold` as a decline of kind `deferred`, both
                              carrying {lane_hook, arm, target}. No new store.
  compare(hook, capability)  -> invoke arm vs hold arm on the LANE'S OWN outcome for each target.
  review()                   -> promotion / demotion proposals, FYI only.

ACTIVE BY DEFAULT, RETIRED ON EVIDENCE (owner direction, 2026-12-06: activate every capability now,
then check effectiveness and retire the ineffective ones; this replaced the 2026-11-29 "offered at
50%, promoted to required within a cap" design). Three states per (hook, capability):

  active   (default) — invoked on every eligible target EXCEPT an ACTIVE_HOLDBACK share, held back
                       only so the effect can be measured on the lane's own outcome.
  retired            — the comparison showed no uplift: invoked on only ACTIVE_HOLDBACK of eligible
                       targets, so evidence keeps arriving and an improved capability can come back.
  vetoed             — the owner held the capability back (`lane_hooks.py veto`); never invoked
                       until cleared (`--clear`).

Before retirement comes improvement: capability_improvement raises an owner question once both arms
hold 15 judged targets and the invoke arm does no better (the improvement conversation). A capability
is PROPOSED for retirement when both arms hold MIN_PER_ARM judged targets and the uplift is still
<= 0; the proposal applies by itself after PROPOSAL_DAYS unless retirement is vetoed
(`lane_hooks.py veto-retirement`, which keeps it `active` and collecting both arms until cleared)
or the uplift recovers (owner-question protocol: non-blocking, auto-expiring default). A retired
capability REACTIVATES when its uplift reaches max(MIN_UPLIFT, 2 standard errors). Legacy states
`offered` and `required` read as `active`. There is no cap on active capabilities: retirement is
the bound, not admission.

Latched-gate check (CLAUDE.md, global): (1) what decrements a proposal: time (PROPOSAL_DAYS, a clock the
module reads, not "someone notices"), a retirement veto, or a recovered uplift; a retired status: the comparison,
which keeps running. (2) Both run while the status holds: the hold arm keeps collecting under
`active` (including with retirement vetoed) and the invoke arm under `retired`. (3) One window: compare() reads
one population, the arm records of this hook, joined to the lane outcome for the same targets. (4) The
review prints invoke n/success, hold n/success and the decision for every row, including "short: k of
MIN_PER_ARM" and "none bound"; an unreadable outcome source prints `unmeasured`, never zero.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import capabilities
from backlog import LIST_ITEM

ACTIVE_HOLDBACK = 0.2
# Per-(hook, capability) overrides, DATA so a restarted comparison does not need its own code path.
#   HOLDBACK     the hold share for an active capability while its pre-registered test runs.
#   ARM_EPOCHS   arm assignments before this time are not counted: the capability was restarted with
#                a different intervention, and mixing the two would measure neither.
#   CAPABILITY_OUTCOME_READERS  a capability whose success at this hook is not the lane's (consulted
#                before HOOK_OUTCOME_READERS).
# deliberate-break-verifier at closer:repair (owner decision 2026-12-12, restart option A): the
# verdict-driven block (deliberate_break_block) split 50/50, judged on the re-run verdict of the same
# issue's next merge (break_premerge.rerun_outcome). Pre-registered bar: PREREGISTERED below.
DBV_RESTART = ("closer:repair", "deliberate-break-verifier")
# runtime-ac-checks at closer:pre-merge (owner decision 2026-12-12, restart option A "pre-merge"): the
# hold arm merges as before, the invoke arm holds the merge for a repair carrying the failing output.
# Split 50/50 (a new hook: nothing to exclude before its epoch). Bar: PREREGISTERED below.
CLOSER_PRE_MERGE_HOOK = "closer:pre-merge"
RAC_PRE_MERGE = (CLOSER_PRE_MERGE_HOOK, "runtime-ac-checks")
# cross-repo-coordination and role-triage at opener:start (owner decision 2026-12-20): split 50/50 so
# their verdict bars (CLEAN_BAR_EVEN) can be reached at their measured arrival rate (10 and 9 a week);
# at 80/20 they projected to 2027-04-29 and 2027-05-12, past the 2027-03-21 stop.
# live-keepalive-supervisor at closer:stall joined them on 2026-12-21 (since 2026-12-23 with
# stall-watcher, STOP_NOTES) (owner decision, with its stop
# moved: PAIR_STOP): at 80/20 it projected 2027-03-22 against a 2027-03-21 stop, and its arrivals fell
# from 29 to 3 a week after the 12-13/14 stall burst.
KEEPALIVE_STALL = ("closer:stall", "live-keepalive-supervisor")
ROLE_TRIAGE_START = ("opener:start", "role-triage")
# The two notes that say WHY a stalled PR's last run stopped: stall-watcher reads a local run's log,
# live-keepalive-supervisor a GitHub run's record. ONE test (owner decision 2026-12-23): alone,
# stall-watcher gets about 4 stalls a week against a bar that needs 175. A target draws once for both
# (SHARED_DRAW), so it carries every note it has or none, and both rows read one pooled bar
# (`_pooled_records`). Counted from STOP_NOTES_EPOCH, after the change is live; earlier draws were separate.
STOP_NOTES = (("closer:stall", "stall-watcher"), KEEPALIVE_STALL)
STOP_NOTES_EPOCH = 1798243200  # 2026-12-26T00:00Z
# redirect-policy decides how a stalled PR should be recovered and redirect-plan writes that decision up
# as the next agent's note: ONE note, ONE test (owner decision 2026-12-25). Drawn apart, 60 of the 70
# PRs denied one of them got the same decision through the other, so neither hold arm was a control.
RECOVERY_NOTES = (("closer:stall", "redirect-policy"), ("closer:stall", "redirect-plan"))
RECOVERY_NOTES_EPOCH = 1798329600  # 2026-12-27T00:00Z
# Every shared draw: its name -> (the pairs that draw together, the time its test counts from).
ONE_TEST: dict[str, tuple[tuple[tuple[str, str], ...], int]] = {
    "stop-notes": (STOP_NOTES, STOP_NOTES_EPOCH),
    "recovery-note": (RECOVERY_NOTES, RECOVERY_NOTES_EPOCH),
}
SHARED_DRAW: dict[tuple[str, str], str] = {
    pair: name for name, (group, _) in ONE_TEST.items() for pair in group
}
EVEN_SPLIT = (("opener:start", "cross-repo-coordination"), ROLE_TRIAGE_START, *SHARED_DRAW)
# Pairs read PER CASE on every eligible target, with no hold arm (owner decision 2026-12-21): their
# situations arrive at 0.25-1 a week, so a randomised bar projected to 2030-2033. The bar is
# PER_CASE_BAR below; the hold share is 0, so `arm` always draws invoke.
FRONTEND_HOOKS = (
    ("closer:repair", "frontend-verifier"),
    ("closer:salvage", "frontend-verifier"),
    ("opener:start", "frontend-verifier"),
)
EPIC_START = ("opener:start", "epic-decomposition")
PER_CASE_PAIRS = (*FRONTEND_HOOKS, EPIC_START)
HOLDBACK: dict[tuple[str, str], float] = {
    DBV_RESTART: 0.5,
    RAC_PRE_MERGE: 0.5,
    **{pair: 0.5 for pair in EVEN_SPLIT},
    **{pair: 0.0 for pair in PER_CASE_PAIRS},
}
ARM_EPOCHS: dict[tuple[str, str], int] = {
    DBV_RESTART: 1797120000,  # 2026-12-13T00:00Z
    **{pair: epoch for group, epoch in ONE_TEST.values() for pair in group},
}
MIN_PER_ARM = 30
MIN_UPLIFT = 0.10
# An arm is judged only once its outcome window has closed. The closer records `met` sooner than it
# records a failure (2026-10-25..12-02, 317 repaired issues: met median 3.4 h after the repair,
# follow-up 9.5 h, parked 11.1 h), so judging early counts the quick successes first and both arms
# read near 100% (0-48 h on 2026-12-02: 13 of 14 met against a 30-day 65%).
JUDGE_AFTER_HOURS = 48
PROPOSAL_DAYS = 7
HOLD_DECLINE_KIND = "deferred"
HOLD_REASON = "held back for comparison at a lane decision point (lane_hooks control arm)"
VETO_REASON = "held back by the owner's veto at a lane decision point (no experiment arm)"
STATUSES = ("active", "retired", "vetoed")
LEGACY_STATUS = {"offered": "active", "required": "active"}


def _state_dir() -> Path:
    return Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator"))


def state_path() -> Path:
    return _state_dir() / "lane-hooks.json"


def load_state(path: Path | None = None) -> dict:
    p = path or state_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


@contextlib.contextmanager
def _state_lock(path: Path | None = None):
    """Serialize the review state's WRITERS (review() with write, veto(), veto_retirement()): each
    re-reads the state under the lock, decides, and saves before the next one reads. Readers (offer,
    at_decision) never take it. Without it two reviews that loaded the same file both save, and the
    second replaces a pre-registered verdict the first froze."""
    p = path or state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.with_name(p.name + ".lock"), "a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def save_state(state: dict, path: Path | None = None) -> None:
    p = path or state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".lane-hooks.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
    os.replace(tmp, p)


def status_of(state: dict, hook: str, capability: str) -> str:
    row = (state.get(hook) or {}).get(capability) or {}
    raw = row.get("status")
    status = LEGACY_STATUS.get(raw, raw) if isinstance(raw, str) else None
    return status if status in STATUSES else "active"


def arm(hook: str, capability: str, target: str, status: str = "active") -> str:
    """Deterministic: the same (hook, capability, target) always lands in the same arm, and the
    capabilities of one SHARED_DRAW land in it together."""
    if status == "vetoed":
        return "hold"
    drawn = SHARED_DRAW.get((hook, capability), capability)
    digest = hashlib.sha256(f"{hook}|{drawn}|{target}".encode()).hexdigest()
    fraction = int(digest[:8], 16) / 0xFFFFFFFF
    holdback = HOLDBACK.get((hook, capability), ACTIVE_HOLDBACK)
    share = holdback if status == "retired" else 1 - holdback
    return "invoke" if fraction < share else "hold"


def offer(
    hook: str,
    *,
    target: str,
    repository: str,
    text: str,
    context: dict | None = None,
    record: bool = True,
    advise: Callable[..., dict] | None = None,
    recorder: Callable[..., Any] | None = None,
    state: dict | None = None,
    prepare: dict[str, Callable[[dict], str | None]] | None = None,
) -> dict:
    """The lane's one call at a decision point. Never raises: a failure returns no invocations.

    `prepare` maps a capability to the function that builds what invoking it would add HERE, from
    `context`. It runs BEFORE the arm is drawn, for both arms, so the two arms come from one
    population: a capability with nothing to add (`None`) is `not_applicable` and gets no arm, and a
    bound capability with no preparer is `no_invoker` and gets no arm either. The invoke arm's text
    is returned in `payload`; the hold arm's is discarded. A veto supplies a forced hold to the
    caller and pauses experiment enrollment: the ledger gets a `deferred` decline that names no arm.
    `recorder` replaces the writer of arm assignments only, so it never sees a vetoed offer."""
    out: dict[str, Any] = {
        "hook": hook,
        "target": target,
        "invoke": [],
        "hold": [],
        "declined": [],
        "not_applicable": [],
        "no_invoker": [],
        "payload": {},
    }
    try:
        if advise is None:
            import capability_advisor

            advise = capability_advisor.advise
        answer = advise(
            text,
            repository=repository,
            surface=hook,
            lane=hook.split(":", 1)[0],
            context=context,
            record=record,
        )
    except Exception as exc:  # noqa: BLE001 - an advisor failure must not stop a lane
        out["error"] = f"advisor unavailable: {type(exc).__name__}: {str(exc)[:160]}"
        return out
    experiment = answer.get("experiment_id") or ""
    out["experiment_id"] = experiment
    state = load_state() if state is None else state
    for cap in answer.get("capabilities") or []:
        cid = cap.get("capability_id")
        if not cid or not cap.get("bound"):
            continue
        if cap.get("auto_declined"):
            out["declined"].append(cid)
            continue
        text_for_invoke: str | None = None
        if prepare is not None:
            fn = prepare.get(cid)
            if fn is None:
                out["no_invoker"].append(cid)
                continue
            try:
                text_for_invoke = fn(context or {})
            except Exception:  # noqa: BLE001 - a preparer failure is not an arm
                text_for_invoke = None
            if not text_for_invoke:
                out["not_applicable"].append(cid)
                continue
        status = status_of(state, hook, cid)
        side = arm(hook, cid, target, status)
        out[side].append(cid)
        if side == "invoke" and text_for_invoke:
            out["payload"][cid] = text_for_invoke
        if record and experiment:
            if status != "vetoed":
                (recorder or _record_arm)(cid, experiment, hook=hook, target=target, side=side)
            elif recorder is None:
                _record_veto(cid, experiment, hook=hook, target=target)
    return out


RUNTIME_AC_BLOCK = (
    "Named acceptance commands for this issue (read from its Acceptance criteria and Tasks by the "
    "Orchestrator's runtime-AC authoring). The closer closes the issue only when these pass on the "
    "merge commit. Run each one in your worktree before you push, put its output in the PR body, and "
    "push only when they pass. If one cannot pass for a reason outside the code, say so with its "
    "output instead of changing code to get around it:"
)


def _issue_commands(context: dict) -> list[str]:
    """The issue's named acceptance commands, authored by runtime_ac.author_issue_spec (literal test
    nodes only; shell snippets never become commands). Empty when the issue names none."""
    import runtime_ac

    target, body = str(context.get("target") or ""), str(context.get("issue_body") or "")
    if not target or not body:
        return []
    spec = runtime_ac.author_issue_spec(target, body)
    return list(
        dict.fromkeys(
            str(check["command"])
            for criterion in spec.get("acceptance_criteria") or []
            for check in criterion.get("checks") or []
            if check.get("type") == "command" and check.get("command")
        )
    )


def _command_list(commands: list[str]) -> str:
    """Every named command, one per line. Both blocks once listed only the first 12 and dropped the
    rest without a word, so an issue naming 13 tests never had its 13th run (review, #1575)."""
    return "\n".join(f"- `{c}`" for c in commands)


def runtime_ac_commands(context: dict) -> str | None:
    """runtime-ac-checks at a repair: the issue's named acceptance commands. None when the issue
    names no runnable command, so that issue gets no arm."""
    commands = _issue_commands(context)
    if not commands:
        return None
    return RUNTIME_AC_BLOCK + "\n" + _command_list(commands)


def deliberate_break_block(context: dict) -> str | None:
    """deliberate-break-verifier, restarted 2026-12-12 (owner decision, option A): text ONLY when
    local_verify's verdict on the PR's head is hollow, naming the hollow tests
    (break_premerge.repair_block; the verdict is recorded before merge, see break_premerge). None
    otherwise, so no arm is drawn. It replaced a paragraph asking the agent to do the break itself,
    which repeated the deliberate-break task 292 of 327 issue bodies already carry (BAR 1 replay
    2026-12-10: 88 vs 88 discriminating of 100 pairs). With no PR in the context (opener:start,
    unbound there the same day) it returns None."""
    import break_premerge

    return break_premerge.repair_block(context)


# Repositories where repo-playbook gets NO arm (owner decision 2026-12-12, option A): the repo's
# committed AGENTS.md already carries the playbook (repo_knowledge.export_agents_md's orch-playbook
# block), and the agent reads it in the checkout, so the hold arm stripping the prompt block is not a
# control. 13 of 13 hold arms drawn 2026-12-06..12 were Workflows targets. Not applicable means no
# arm: the dispatcher still injects the block there, as on every other dispatch. Remove a repo here
# once its AGENTS.md export is arm-aware.
PLAYBOOK_ARMLESS_REPOS: dict[str, str] = {
    "stranske/Workflows": "AGENTS.md carries the orch-playbook block, so a hold arm is no control",
}


def repo_playbook_block(context: dict) -> str | None:
    """repo-playbook as a brief: repo_knowledge.context_for, the block dispatcher.build_prompt appends.
    Read-only (no heartbeat: append_context records that for a real dispatch). None for a repo the
    playbook does not cover, and for a repo in PLAYBOOK_ARMLESS_REPOS."""
    import repo_knowledge

    target = str(context.get("target") or "")
    if not target or target.split("#", 1)[0] in PLAYBOOK_ARMLESS_REPOS:
        return None
    return repo_knowledge.context_for(target, lane=str(context.get("lane") or "opener")) or None


# ---- Full-test program (owner rule 2026-12-06): each capability is tested where it would help ----
# Labels alone almost never mark these situations (409 opener starts, 30 d to 2026-12-06: 0 epic,
# 0 codemod, 2 cross-repo, 5 testgen by label). Each preparer reads the label OR a specific signal in
# the issue's own text and returns None otherwise, so an arm is drawn only where the situation is.

FLEET_REPOS = (
    "Workflows",
    "Travel-Plan-Permission",
    "Trend_Model_Project",
    "Portable-Alpha-Extension-Model",
    "Counter_Risk",
    "Manager-Database",
    "Inv-Man-Intake",
    "Pension-Data",
    "Ready",
    "trip-planner",
    "learning-management-system",
    "Fine-Art-Archive",
    "Orchestrator",
    "Doc-Lineage",
    "Deliverable-Render",
    "Manager-Mosaic",
    "Manager-Diagnostics",
)  # fmt: skip  (the 17-repo lane fleet; Template is reached by template sync, sync-core's path)


def _label_class(context: dict) -> str:
    import backlog

    return backlog.classify([str(x) for x in context.get("labels") or []])


def _tasks(body: str) -> list[str]:
    m = re.search(r"##\s*Tasks(.*?)(\n##\s|\Z)", body or "", re.S | re.I)
    return re.findall(rf"^\s*{LIST_ITEM}\s*\[[ xX]\]\s*(.+)$", m.group(1) if m else "", re.M)


def _top_level_tasks(body: str) -> list[str]:
    """The Tasks section's checkboxes at its shallowest indent: nested sub-steps are not tasks.

    sync-core's finding issues nest the steps of each fix under it (stranske/Ready#689: 2 tasks,
    11 sub-steps, already decomposed), and counting the sub-steps made 5 of the 29 epic-sized
    issues in the 2026-12-13 window."""
    m = re.search(r"##\s*Tasks(.*?)(\n##\s|\Z)", body or "", re.S | re.I)
    rows = re.findall(rf"^([ \t]*){LIST_ITEM}\s*\[[ xX]\]\s*(.+)$", m.group(1) if m else "", re.M)
    if not rows:
        return []
    shallowest = min(len(indent.expandtabs(4)) for indent, _ in rows)
    return [task for indent, task in rows if len(indent.expandtabs(4)) == shallowest]


TEST_WORK = re.compile(r"\btests?\b|coverage|pytest|\bassert", re.I)


def is_test_work(context: dict) -> bool:
    if _label_class(context) == "testgen":
        return True
    tasks = _tasks(str(context.get("issue_body") or ""))
    title = str(context.get("title") or "")
    share = sum(1 for t in tasks if TEST_WORK.search(t)) / len(tasks) if tasks else 0.0
    return bool(TEST_WORK.search(title)) and share >= 0.6


TESTGEN_BLOCK = (
    "Most of this issue's work is tests. Before you commit, run the Orchestrator test-generation "
    "acceptance gate on the tests you add, from the repository root:\n"
    "  python3 {gate} --repo . --source <module under test> [--source ...] "
    "--baseline-pytest-args '<the existing tests for those modules>' "
    "--candidate-pytest-args '<the same plus your new tests>' --base-ref origin/main\n"
    "It fails hollow tests (ones that still pass with the code reverted) and tests that add no "
    "covered lines. Run it with the interpreter the repo's tests use; it needs pytest and coverage. "
    "Iterate until it passes and paste its result in the PR body. Do not edit the "
    "gate or its helpers; if it looks wrong, say so in the PR body."
)


def testgen_block(context: dict) -> str | None:
    if not is_test_work(context):
        return None
    import testgen_lane

    return TESTGEN_BLOCK.format(gate=testgen_lane.TESTGEN_GATE)


CROSS_REPO_DEPENDENCY = re.compile(
    r"\b(pin|pinned|pins|consumes?|consumer'?s?|downstream|upstream|depends on|must (?:also|first)|"
    r"after .{0,20} lands|import(?:er|s)? .{0,30} from|join test|reads? .{0,20}(?:store|schema)|"
    r"writes? .{0,20}(?:store|schema)|contract|schema)\b",
    re.I,
)
# sync-core files these from a sync PR and routes them itself (its own decision point, sync:handoff):
# the fix lands in the source repo and reaches consumers through the sync, so there is no order to plan.
SYNC_CORE_FINDING = re.compile(
    r"surfaced by sync-core|^(?:shipment-caused|pre-existing):", re.I | re.M
)


def dependent_repos(context: dict) -> list[str]:
    """Other fleet repos the issue says this change depends on or must be followed by: a repo named
    on the SAME line as a dependency word (pin, consumer, schema, contract...). A repo named in
    passing, or a sync-core finding, is not cross-repo work (2026-12-06: the looser any-line rule
    fired on 64 of 227 local starts, most of them sync findings and propagation checks)."""
    own = str(context.get("target") or "").split("#")[0].split("/")[-1]
    body = f"{context.get('title') or ''}\n{context.get('issue_body') or ''}"
    if _label_class(context) == "cross_repo":
        labelled = [r for r in FLEET_REPOS if r != own and re.search(rf"\b{re.escape(r)}\b", body)]
        return labelled or ["(see the issue)"]
    if SYNC_CORE_FINDING.search(body):
        return []
    named: list[str] = []
    for line in body.splitlines():
        if not CROSS_REPO_DEPENDENCY.search(line) or re.search(
            r"\bdo not (?:alter|change|edit)\b", line, re.I
        ):
            continue
        for r in FLEET_REPOS:
            if r != own and r not in named and re.search(rf"\b{re.escape(r)}\b", line):
                named.append(r)
    return named


CROSS_REPO_BLOCK = (
    "This change depends on, or must be followed by, work in {repos}. Before you change code, write a "
    "short 'Cross-repo order' section in the PR body: which repo lands first, the exact version, "
    "commit or artifact the other side pins or consumes, and what the other repo must change after "
    "this merges (cross_repo_lane.py's barrier rule: source sealed before canary, canary green before "
    "the rest). Change only this repository; never open branches, issues or PRs elsewhere. If the "
    "other side is not ready, say what is missing instead of working around it."
)


def cross_repo_block(context: dict) -> str | None:
    repos = dependent_repos(context)
    return CROSS_REPO_BLOCK.format(repos=", ".join(repos)) if repos else None


REPEATED_CHANGE = re.compile(
    r"\b(?:replace|rename|migrate|convert|rewrite|update|change|switch|move)\b[^.\n]{0,60}"
    r"\b(?:every|all|each|\d{2,})\s+(?:call\s*sites?|callers?|occurrences?|usages?|uses|files)\b",
    re.I,
)


# The shape the fleet's issues actually use for one fix applied at many sites (2026-12-07): a count
# of ten or more sites, alerts or files, and a task that applies the change "at/on/for each" one
# (the zizmor remediation issues: 21 template-injection alerts across 12 files, 18 github-app
# sites). REPEATED_CHANGE alone matched 0 of 244 local opener starts in the 30 days to 2026-12-07.
MANY_SITES = re.compile(
    r"\b(\d{2,})\s+(?:[\w`'./-]+\s+){0,3}?(?:alerts?|sites?|call\s*sites?|occurrences?|usages?|"
    r"callers?|files)\b",
    re.I,
)
EACH_SITE_TASK = re.compile(r"^\s*[-*]\s*\[[ xX]\]\s*(?:at|on|for|in)\s+each\b", re.I | re.M)


def is_repeated_change(context: dict) -> bool:
    if _label_class(context) == "codemod":
        return True
    body = f"{context.get('title') or ''}\n{context.get('issue_body') or ''}"
    if re.search(r"coverage", str(context.get("title") or ""), re.I):
        return False
    if REPEATED_CHANGE.search(body):
        return True
    many = any(int(m.group(1)) >= 10 for m in MANY_SITES.finditer(body))
    return many and bool(EACH_SITE_TASK.search(body))


CODEMOD_BLOCK = (
    "This issue repeats one change across many sites. Do it as a codemod, not as hand edits: write "
    "the transformation once (a script, ast-grep/libcst rule or sed with an anchored pattern), run it "
    "in dry-run and read the full list of sites it would touch, then apply it. Put the rule, the "
    "dry-run site count and any sites you excluded (with why) in the PR body, so a reviewer checks "
    "one rule instead of every hunk. Hand-fix only the sites the rule cannot express, and list them."
)


def codemod_block(context: dict) -> str | None:
    return CODEMOD_BLOCK if is_repeated_change(context) else None


def is_epic_sized(context: dict) -> bool:
    if _label_class(context) == "epic":
        return True
    if "[epic]" in str(context.get("title") or "").lower():
        return True
    return len(_top_level_tasks(str(context.get("issue_body") or ""))) >= 12


EPIC_BLOCK = (
    "This issue is epic-sized ({n} tasks). Before writing code, put a subtask plan in the PR body in "
    "epic_lane.py's shape: each subtask with its tasks, its dependencies and its own check, in "
    "integration order. Implement the subtasks in that order, one commit each, running each one's "
    "check before the next. If time runs out, stop at a subtask boundary and list the remaining "
    "subtasks as unchecked in the PR body rather than leaving one half done."
)


def epic_block(context: dict) -> str | None:
    if not is_epic_sized(context):
        return None
    n = len(_top_level_tasks(str(context.get("issue_body") or ""))) or "many"
    return EPIC_BLOCK.format(n=n)


# repo-playbook's effect is applied by dispatcher.delegate (repo_knowledge.append_context on every
# brief), so the hook cannot ADD it on the invoke arm; it REMOVES it on the hold arm instead. The
# hold arm's brief carries this marker and the dispatcher strips it and skips the playbook.
FRONTEND_PATH = re.compile(r"[\w./-]+\.(?:tsx|jsx|vue|svelte|html|css|scss)\b", re.I)
FRONTEND_BLOCK = (
    "## Verify the UI in a browser (frontend-verifier)\n"
    "This change touches UI files ({files}). A passing unit test does not show that the page "
    "works. Serve the app locally, then check readiness and drive each interaction the issue "
    "names through the accessibility tree:\n"
    "    python3 ~/.codex/orchestrator-mirror/frontend_verify.py --doctor --start-browser\n"
    "    python3 ~/.codex/orchestrator-mirror/frontend_verify.py --url <served URL> "
    "--click-text '<control>' --then-text '<text that should appear>' "
    "--assert 'role:<role>=<name>'\n"
    "Fix what fails, and paste each final JSON result into the PR body under "
    "`Frontend verification`. If the app cannot be served on this machine, say so there with the "
    "error instead."
)


def frontend_files(context: dict) -> list[str]:
    """UI files the work touches: the PR's own paths (at a repair or salvage) and the files the
    issue names. 7 of 227 local opener starts (30 d to 2026-12-06) name one."""
    found: list[str] = []
    for path in context.get("paths") or []:
        if FRONTEND_PATH.fullmatch(str(path)):
            found.append(str(path))
    text = f"{context.get('title') or ''}\n{context.get('issue_body') or ''}"
    found += [m.group(0) for m in FRONTEND_PATH.finditer(text)]
    return list(dict.fromkeys(f.lstrip("/") for f in found))


def frontend_block(context: dict) -> str | None:
    files = frontend_files(context)
    if not files:
        return None
    shown = ", ".join(files[:4]) + (f" and {len(files) - 4} more" if len(files) > 4 else "")
    return FRONTEND_BLOCK.format(files=shown)


# ---- closer:stall (2026-12-07): the four stall/redirect capabilities at a stalled-PR continuation ----
# When an agent PR's head sits unchanged an hour with failing checks, the closer rotates the agent
# (pr-nudge), then continues the PR's branch with a local agent while the judge keeps proceeding.
# The continuation brief said WHAT is left, never WHY the work stopped. 30 days to 2026-12-07: 166
# stalled PRs, 128 reached a continuation (298 dispatches), 65 reached a second one (so a prior local
# attempt's log exists), 120 of the 128 carry keepalive's own state marker. The closer passes
# `context["stall"]`: the stalled PR, the closer's attempt count, prior agents, the last local
# attempt's log, the PR's labels, the chosen next agent, and the PR's last keepalive-state comment.
# Each preparer returns None where its own observation is absent, so the arm is drawn only there.


def _stall(context: dict) -> dict:
    stall = context.get("stall")
    return stall if isinstance(stall, dict) else {}


def keepalive_payload(context: dict) -> dict | None:
    """The PR's last keepalive-state payload, parsed by keepalive_shadow (the one parser)."""
    import keepalive_shadow

    return keepalive_shadow.extract_state_payload(
        str(_stall(context).get("keepalive_comment") or "")
    )


def stall_report(context: dict) -> tuple[dict, list[dict]] | None:
    """A watch-shaped report of the stalled worker plus the attempt history, from the best
    observation the closer has: the last LOCAL attempt's log (watch.classify_lane), else keepalive's
    own state (keepalive_shadow.synthesize_report), else the closer's decision alone (stalled, no
    hint). The pid is never passed: the run is over and its pid may have been reused, so the log's
    age decides. Every prior closer attempt came back to the stalled path, so each is one stall in
    the history redirect_policy counts. None without a stall context."""
    stall = _stall(context)
    if not stall:
        return None
    target = str(stall.get("pr") or context.get("target") or "")
    paths = [str(p) for p in context.get("paths") or [] if p]
    agents = [str(a) for a in stall.get("agents") or [] if a]
    payload = keepalive_payload(context)
    report: dict | None = None
    if stall.get("log"):
        log_path = Path(str(stall["log"]))
        if log_path.is_file():
            import watch

            report = watch.classify_lane(
                agent=agents[-1] if agents else "",
                target=target,
                lane="closer-repair",
                log=str(log_path),
                expected_paths=paths,
                # The closer continues only after that run ended, so no log age means "still working":
                # a log written a minute ago would otherwise read `progress` and the policy `wait`.
                stale_seconds=0,
                credit=False,
            )
            report["source"] = "local-attempt"
            if report.get("state") == "missing":
                report = None
    if report is None:
        if payload is not None:
            report = keepalive_report(target, payload, stall.get("pr_labels") or [])
        else:
            report = {
                "state": "stalled",
                "recommended_action": "inspect",
                "signals": {},
                "hints": [],
                "drift": {"severity": "none", "findings": []},
                "errors": [],
                "agent": agents[-1] if agents else "",
                "source": "closer",
            }
    report.update(target=target, lane="closer-repair", task_type="implement")
    report.setdefault("expected_paths", paths)
    report.pop("policy_decision", None)  # decided below with the closer's history, never watch's
    report.pop("redirect_plan", None)
    history = [{"state": "stalled"}] * max(0, int(stall.get("attempt") or 0))
    return report, history


def keepalive_report(target: str, payload: dict, labels: list) -> dict:
    """A watch-shaped report of the stalled PR read from keepalive's own record.

    The closer has judged the PR stalled, so keepalive's last live reading (`running`/`progress`
    from a round an hour ago) becomes `stalled`, keeping its drift (churn) and label hints. Until
    2026-12-10 the closer's takeover was passed as escalation instead, and every first continuation
    of a keepalive PR read `redirect: the lane's driver escalated` (10 of 10 redirect-policy
    decisions from this branch, 2026-12-07..12-10), whatever keepalive's record said. Now only
    keepalive's own escalation (needs-human / needs-attention, or its attention marker) reads as
    escalated, and failed agent runs past keepalive's threshold are the root cause
    (`keepalive_supervisor.stop_reading`)."""
    import keepalive_shadow
    import keepalive_supervisor

    signals = keepalive_shadow.normalize_signals(target, payload, pr_state="open", labels=labels)
    report = keepalive_shadow.synthesize_report(signals)
    if report.get("state") in ("running", "progress"):
        report.update(state="stalled", recommended_action="inspect")
    reading = keepalive_supervisor.stop_reading(signals, payload)
    if reading["reading"] == "runs_failed":
        report.setdefault("hints", []).append({"kind": "fatal", "detail": reading["cause"]})
    report.update(agent="keepalive", source="keepalive-state", keepalive_reading=reading["reading"])
    return report


STALL_WATCH_HEAD = (
    "## Why the previous attempt stopped (stall-watcher)\n"
    "The closer's last continuation of this PR ({agent}, attempt {attempt}) was classified "
    "`{state}` from its own log."
)
STALL_WATCH_TAIL = (
    "Do not repeat what stopped it. If the cause is outside the code (authentication, rate "
    "limit, network, a provider error), say so in the PR body with the line above instead of "
    "changing code to get around it."
)


def stall_watch_block(context: dict) -> str | None:
    """stall-watcher: the last local attempt classified from its log (state, root-cause hints, the
    log's last lines). None when no local attempt ran yet or its log cannot be read."""
    got = stall_report(context)
    if not got or got[0].get("source") != "local-attempt" or got[0].get("state") == "missing":
        return None
    report, _ = got
    stall = _stall(context)
    lines = [
        STALL_WATCH_HEAD.format(
            agent=report.get("agent") or "an agent",
            attempt=stall.get("attempt") or 1,
            state=report.get("state"),
        )
    ]
    hints = [f"- {h.get('kind')}: {h.get('detail')}" for h in report.get("hints") or []]
    lines += ["Root-cause hints from its log:", *hints] if hints else ["Its log names no cause."]
    tail = str(report.get("log_tail") or "").strip()
    if tail:
        lines += ["Its last log lines:", "```", tail[-800:], "```"]
    lines.append(STALL_WATCH_TAIL)
    return "\n".join(lines)


STALL_DIRECTIVES = {
    "redirect": (
        "The previous worker stopped on a cause outside the task. Take the work over with your own "
        "approach; do not resume its last step as it was."
    ),
    "decompose": (
        "This PR has stalled {n} times. Do not attempt every remaining task at once: finish the "
        "smallest remaining task that has its own check, push it green, then the next. If time "
        "runs out, leave the unfinished tasks unchecked in the PR body and say which they are."
    ),
    "inspect": (
        "Before changing code, read the PR's failing checks and write one line in the PR body "
        "naming what blocked the previous attempt. Fix that first."
    ),
    "collect": (
        "The previous worker left changes. Start from them (`git status`, `git diff`, the branch's "
        "last commits), keep what is right, and finish from there instead of starting over."
    ),
}


def stall_recovery_note(context: dict) -> str | None:
    """redirect-policy and redirect-plan: the history-aware recovery decision for this stall, written
    up as the one note the next agent gets (redirect_plan.recovery_note). The root-cause hints and log
    lines are stall-watcher's note, so they are left out. None for `wait` (a live worker is not taken
    over) or without a stall context."""
    got = stall_report(context)
    if not got:
        return None
    import redirect_plan
    import redirect_policy

    report, history = got
    decision = redirect_policy.decide(report, history)
    step = STALL_DIRECTIVES.get(str(decision.get("action")), "").format(n=len(history))
    return redirect_plan.recovery_note({**report, "policy_decision": decision}, step=step) or None


KEEPALIVE_TAKEOVER = "closer-core stalled-PR continuation"


def keepalive_supervisor_block(context: dict) -> str | None:
    """live-keepalive-supervisor: what keepalive already did on this PR (rounds, failures, tasks it
    attempted, its last action) and the supervisor's reading of why keepalive stopped, with what that
    asks of the next worker (keepalive_supervisor.stop_reading). The closer's continuation is the
    takeover the supervisor waits for (`lane_takeover`), which decides eligibility. None when the PR has no
    keepalive-state marker or the supervisor finds it ineligible (no `agents:keepalive` label)."""
    payload = keepalive_payload(context)
    stall = _stall(context)
    if payload is None or not stall:
        return None
    import keepalive_shadow
    import keepalive_supervisor

    target = str(stall.get("pr") or context.get("target") or "")
    signals = keepalive_shadow.normalize_signals(
        target, payload, pr_state="open", labels=stall.get("pr_labels") or []
    )
    signals["lane_takeover"] = KEEPALIVE_TAKEOVER
    plan = keepalive_supervisor.plan_for_signals(signals)
    if not plan.get("eligible"):
        return None
    raw_tasks = payload.get("tasks")
    tasks: dict = raw_tasks if isinstance(raw_tasks, dict) else {}
    lines = [
        "## What keepalive already did on this PR (live-keepalive-supervisor)",
        f"Rounds: {signals['iteration']} of {signals['max_iterations'] or '?'}; "
        f"{signals['consecutive_no_progress']} in a row with no activity; "
        f"{signals['rounds_without_task_completion']} with commits but no task completed; "
        f"{signals['failure_count']} failed (threshold {signals['failure_threshold']}). "
        f"Gate: {signals['gate_conclusion'] or 'unknown'}. Tasks: "
        f"{tasks.get('total', '?')} total, {tasks.get('unchecked', '?')} unchecked. "
        f"Its last action: {payload.get('last_action') or '?'} "
        f"({payload.get('last_reason') or 'no reason recorded'}).",
    ]
    # `no-focus` is keepalive's placeholder for a round that named no task, not a task.
    attempted = [
        str((t or {}).get("task") or "")[:200]
        for t in payload.get("attempted_tasks") or []
        if isinstance(t, dict) and t.get("task") and t.get("task") != "no-focus"
    ]
    if attempted:
        lines += ["Tasks keepalive attempted (do not retry one the same way):"]
        lines += [f"- {t}" for t in attempted[-6:]]
    # Why keepalive stopped, from its own record. Until 2026-12-10 this line printed the escalation
    # verdict, which the takeover above decides alone: "redirect: the lane's driver escalated" in all
    # 12 continuations, a fact the worker already had (keepalive_supervisor.STOP_READINGS).
    reading = keepalive_supervisor.stop_reading(signals, payload)
    lines.append(f"Supervisor's reading ({reading['reading']}): {reading['cause']}.")
    lines.append(reading["directive"])
    return "\n".join(lines)


# role-triage at a start (2026-12-07). The hourly triage role (triage_shadow, a router-chosen LLM
# over the opener's own open-issue population) judges each issue work_now / defer / needs_scope /
# skip / monitor. Its ORDERING is consumed only behind ORCH_TRIAGE_CONSUME (left off); its per-issue
# SCOPE verdict had no consumer, and the opener started every issue it flagged. In the 30 days to
# 2026-12-07, issues whose majority verdict was needs_scope ended not met 10 of 33 times against 25
# of 148 for work_now. The preparer reads the latest verdict the role already wrote (no model call
# here) and applies only when it flags the issue; the brief asks the agent to settle that point.
TRIAGE_FLAGS = frozenset({"needs_scope", "skip", "monitor"})
TRIAGE_MAX_AGE_S = 7 * 86400
TRIAGE_TAIL_BYTES = 4_000_000  # first read; doubled until it reaches past the 7-day window
TRIAGE_BLOCK = (
    "## Scope check (Orchestrator triage)\n"
    "The triage role, reading this issue against the open backlog, judged it `{action}`: {reason}\n"
    "Settle that point before you change code. Say in the PR body how you read it and why, keep "
    "the change inside the issue's Tasks, and if the issue cannot be done as written, say what is "
    "missing in the PR body instead of guessing."
)


def _row_ts_s(line: str) -> float | None:
    """A corpus row's `ts` in seconds, or None when the row has no usable nanosecond stamp. A
    missing, null or zero stamp is None rather than epoch 0, which would read as older than any
    window and stop the read early."""
    try:
        row = json.loads(line)
    except ValueError:
        return None
    if not isinstance(row, dict):
        return None
    ts_ns = row.get("ts")
    if type(ts_ns) is not int or not 0 < ts_ns <= 2**63 - 1:
        return None
    return ts_ns / 1e9


def _window_lines(path: Path, now: float) -> list[str]:
    """The corpus lines covering at least TRIAGE_MAX_AGE_S: a tail read, doubled until its first
    row with a usable stamp is older than the window or the read reaches the start of the file.
    A fixed tail could cut a verdict still inside the window when many rows land in a few days;
    rows without a usable stamp, or stamped in the future, never decide the read."""
    size = path.stat().st_size
    chunk = TRIAGE_TAIL_BYTES
    while True:
        start = max(0, size - chunk)
        with path.open("rb") as fh:
            fh.seek(start)
            lines = fh.read().decode("utf-8", "replace").splitlines()
        if start == 0:
            return lines
        for line in lines[1:]:  # lines[0] is usually cut by the seek
            ts = _row_ts_s(line)
            if ts is None or ts > now:
                continue
            if now - ts > TRIAGE_MAX_AGE_S:
                return lines
            break
        chunk *= 2


def triage_verdict(target: str, *, path: Path | None = None, now: float | None = None) -> dict:
    """The latest valid triage recommendation for `target` within TRIAGE_MAX_AGE_S, or {}."""
    if not target:
        return {}
    if path is None:
        import triage_shadow

        path = triage_shadow.corpus_path()
    now = time.time() if now is None else now
    try:
        lines = _window_lines(Path(path), now)
    except FileNotFoundError:
        return {}  # the role has written nothing yet: no verdict, not a fault
    except OSError as exc:  # fail open, but never silently: a broken reader is not "no verdict"
        print(
            f"lane_hooks: triage corpus unreadable ({type(exc).__name__}: {exc})", file=sys.stderr
        )
        return {}
    want = target.lower()
    latest = {}
    latest_ns = 0
    # Scan newest append first so equal timestamps keep the last appended row.
    for line in reversed(lines):
        parsed = _live_recommendations(line)
        if parsed is None:
            continue
        ts_ns, recs = parsed
        ts = ts_ns / 1e9
        if not latest_ns < ts_ns or ts > now or now - ts > TRIAGE_MAX_AGE_S:
            continue
        for rec_target, rec in recs:
            if rec_target == want:
                latest = {**rec, "ts": ts}
                latest_ns = ts_ns
                break
    return latest


def _live_recommendations(line: str) -> tuple[int, list[tuple[str, dict]]] | None:
    """(ts_ns, [(target lowercased, rec)]) for a valid live triage row, else None. The one reading
    of a corpus row, shared by the preparer (triage_verdict) and the gate's start-time index."""
    from roles import TRIAGE_ACTIONS

    try:
        row = json.loads(line)
    except ValueError:
        return None  # the first line of a tail read is usually cut
    # A replayed proposal (`live_proposal` false, written by the triage_shadow CLI) is not the
    # role's judgment of the live backlog; record_cycle's ranking gate skips it too.
    if not isinstance(row, dict) or not row.get("triage_valid") or not row.get("live_proposal"):
        return None
    ts_ns = row.get("ts")
    if type(ts_ns) is not int or not 0 < ts_ns <= 2**63 - 1:
        return None
    recommendations = row.get("recommendations")
    if not isinstance(recommendations, list):
        return None
    recs = [
        (rec["target"].lower(), rec)
        for rec in recommendations
        if isinstance(rec, dict)
        and isinstance(rec.get("target"), str)
        and isinstance(rec.get("action"), str)
        and rec["action"] in TRIAGE_ACTIONS
    ]
    return ts_ns, recs


def triage_class(action: Any) -> str:
    """What a start saw: `flagged` (needs_scope/skip/monitor), `work_now`, `defer`, or `none`."""
    if action in TRIAGE_FLAGS:
        return "flagged"
    return action if action in ("work_now", "defer") else "none"


def triage_verdict_index(
    *, since: float, path: Path | None = None
) -> dict[str, list[tuple[float, str]]]:
    """Every live verdict at or after `since - TRIAGE_MAX_AGE_S`, per lowercased target, in append
    order: one read of the corpus for many start-time lookups (`verdict_at`). Raises OSError when
    the corpus cannot be read: the caller reports unmeasured, never "no verdict"."""
    if path is None:
        import triage_shadow

        path = triage_shadow.corpus_path()
    index: dict[str, list[tuple[float, str]]] = {}
    floor = since - TRIAGE_MAX_AGE_S
    with Path(path).open(encoding="utf-8") as fh:
        for line in fh:
            parsed = _live_recommendations(line)
            if parsed is None or parsed[0] / 1e9 < floor:
                continue
            for target, rec in parsed[1]:
                index.setdefault(target, []).append((parsed[0] / 1e9, rec["action"]))
    for rows in index.values():
        rows.sort(key=lambda r: r[0])  # stable: equal stamps keep append order, the last one wins
    return index


def verdict_at(index: dict[str, list[tuple[float, str]]], target: str, at: float) -> str:
    """triage_class of the latest verdict at or before `at` within TRIAGE_MAX_AGE_S, as the
    preparer would have read it at that moment."""
    latest = None
    for ts, action in index.get(target.lower(), []):
        if ts > at:
            break
        latest = (ts, action)
    if latest is None or at - latest[0] > TRIAGE_MAX_AGE_S:
        return "none"
    return triage_class(latest[1])


def triage_scope_block(context: dict) -> str | None:
    verdict = triage_verdict(str(context.get("target") or ""))
    if verdict.get("action") not in TRIAGE_FLAGS:
        return None
    reason = " ".join(str(verdict.get("reason") or "no reason recorded").split())[:800]
    return TRIAGE_BLOCK.format(action=verdict["action"], reason=reason)


def _mined_playbook_block(context: dict) -> str | None:
    import playbook_miner

    return playbook_miner.mined_block(context)


PLAYBOOK_HOLD_MARKER = "<!-- lane-hook:repo-playbook=hold -->"
DISPATCHER_APPLIED = frozenset({"repo-playbook"})


def strip_playbook_hold(prompt: str) -> tuple[str, bool]:
    """(prompt without the marker, whether the marker was there)."""
    if PLAYBOOK_HOLD_MARKER not in prompt:
        return prompt, False
    return prompt.replace(PLAYBOOK_HOLD_MARKER, "").rstrip(), True


# ---- closer:judge (2026-12-08): partitioned-review where the judge's diff is cut --------------
# The closer's judge reads a PR's diff cut at JUDGE_DIFF_CUT characters (closer-core
# GitHub.pr_diff). Measured 2026-12-08: 151 of 482 merged fleet PRs in 30 days were larger
# (closer pr-evidence line counts x 50 chars/line); the judge ruled on ~80 distinct PRs in that
# time, so ~25 large judged PRs a month. Owner decision 2026-12-08 ("Activate, capped"): offer
# partitioned-review there as a lane-hook arm, at most partitioned_review.DIFF_MAX_PARTITIONS parts
# per PR. The closer calls this hook ONLY when the full diff is over the cut, and the preparer
# checks again, so no arm is drawn for a diff the judge already sees whole. The preparer only
# decides applicability (cheap, for both arms); the model calls run after the draw, on the invoke
# arm only (ARM_RUNNERS), so the hold arm costs nothing. Scored by judge_outcome (2026-12-10), from
# truth the judge did not write; until then it read the closer's disposition, which IS the ruling.
#
# UNBOUND 2026-12-12 (owner decision, option A of the partitioned-review assessment): the reader's
# notes changed the substitute judge's ruling in 3 of 52 replayed pairs, net -1, and most judge gaps
# are evidence no diff reader can close. The preparer and runner left PREPARERS and ARM_RUNNERS
# (git history has them: judge_partition_applies / judge_partition_review); capability_advisor
# declares the hook NO_BINDING, and at_decision answers an unbound hook without an advisor call.
# The hook name, the cut and judge_outcome stay: closer-core still calls the hook, and the arms
# drawn from 2026-12-09 to 2026-12-12 are still scored by that reader.
CLOSER_JUDGE_HOOK = "closer:judge"
JUDGE_DIFF_CUT = 30_000


# What a capability's invoke arm RUNS after the draw, where its effect costs model calls: the
# preparer above decides applicability for both arms, and only the invoke arm pays. A runner
# returns {"text": ..., ...}; without text (it failed, or found nothing it could hand over) the
# capability is listed in `run_failed` and adds nothing, so the lane goes ahead exactly as on the
# hold arm. The arm stays recorded as drawn (intention to treat): a failed run is the invoke arm's
# own result, never moved to hold.
# closer:pre-merge (runtime-ac-checks restart, owner decision 2026-12-12, option A "pre-merge"). closer-core
# asks runtime_ac_gate.premerge_status before a merge; the issue's named checks run on the exact head about to
# merge, and only a CONFIRMED failure (an assertion failure, reproduced, in a test CI does not run) reaches this
# hook. The invoke arm holds the merge and the repair brief carries this block; the hold arm merges as today.
# closer-core is inert at this hook until the deployed lane_hooks has CLOSER_PRE_MERGE_HOOK.
def premerge_hold_block(context: dict) -> str | None:
    """The failing checks on the held head, with their output; None unless the check confirmed."""
    import runtime_ac_gate

    return runtime_ac_gate.premerge_hold_text(context.get("premerge") or {})


ARM_RUNNERS: dict[str, Callable[[dict], dict]] = {
    # partitioned-review ran here at closer:judge from 2026-12-09 to 2026-12-12 (see above).
}


# What invoking a capability adds at a lane decision point. A bound capability without an entry
# here is reported `no_invoker` and never drawn into an arm: an arm that changes nothing would
# measure nothing.
PREPARERS: dict[str, Callable[[dict], str | None]] = {
    "runtime-ac-checks": runtime_ac_commands,
    # A preparer acts at a lane hook only where a `<lane>:<decision>` surface binds its capability.
    # deliberate-break-verifier is bound at closer:repair since 2026-12-04 (verdict-driven since the
    # 2026-12-12 restart; unbound at opener:start that day). Since
    # 2026-12-06 repo-playbook is bound there too: its preparer only decides applicability (the repo
    # has a playbook), because the dispatcher adds the text; the hold arm removes it (see
    # PLAYBOOK_HOLD_MARKER). The other four read the issue's label or text (full-test program).
    "deliberate-break-verifier": deliberate_break_block,
    "repo-playbook": repo_playbook_block,
    "testgen-lane": testgen_block,
    "cross-repo-coordination": cross_repo_block,
    "codemod-campaign": codemod_block,
    "epic-decomposition": epic_block,
    "frontend-verifier": frontend_block,
    # closer:stall (2026-12-07): each reads the closer's `stall` context; see stall_report.
    "stall-watcher": stall_watch_block,
    "redirect-policy": stall_recovery_note,  # one note for the pair: RECOVERY_NOTES
    "redirect-plan": stall_recovery_note,
    "live-keepalive-supervisor": keepalive_supervisor_block,
    "role-triage": triage_scope_block,
    # partitioned-review left closer:judge on 2026-12-12; its comparison is OWN_SITUATION's PRC-1.
    # repo-playbook restart (2026-12-12): the failure-mined rules as a replay arm for the
    # signature-scored trial. No surface binds it, so no live lane draws it; replay_trial reads it.
    "repo-playbook-mined": _mined_playbook_block,
}


def unbound_hook(hook: str) -> bool:
    """True when capability_advisor declares `hook` and binds nothing there (only NO_BINDING). An
    undeclared hook is not unbound: tests and new hooks pass their own advisor."""
    try:
        import capability_advisor

        bindings = capability_advisor.SURFACE_BINDINGS.get(hook)
        return isinstance(bindings, dict) and not [
            k for k in bindings if k != capability_advisor.NO_BINDING
        ]
    except Exception:  # noqa: BLE001 - unreadable bindings: let offer() decide, as before
        return False


# A capability whose invoke text at ONE hook differs from its text everywhere else (PREPARERS is keyed
# by capability). runtime-ac-checks names the issue's commands at closer:repair; at closer:pre-merge it
# carries the checks that failed on the head the closer was about to merge.
HOOK_PREPARERS: dict[tuple[str, str], Callable[[dict], str | None]] = {
    RAC_PRE_MERGE: premerge_hold_block,
}


def hook_preparers(hook: str) -> dict[str, Callable[[dict], str | None]]:
    return {**PREPARERS, **{c: fn for (h, c), fn in HOOK_PREPARERS.items() if h == hook}}


# A REMOTE start (opener-core labels the issue `agent:<X>` and hosted keepalive runs it) has no brief:
# the keepalive prompt carries the PR body's Scope, Tasks and Acceptance, which PR metadata copies from
# the source issue (Workflows docs/keepalive/GoalsAndPlumbing.md §6, §12). So a remote start's
# invoke-arm text is delivered INSIDE the issue's scope section, between these markers. 37 of 119
# opener starts with a recorded mode (2026-12-09 to 2026-12-13) were remote and drew no arm for any
# opener:start capability. `start_mode: "remote"` in the context marks such a start.
REMOTE_START = "remote"


def names_local_path(text: str) -> bool:
    """Whether a brief names a file on this machine: the home directory (spelt `~/` or in full) or
    this module's own directory. testgen-lane's gate and frontend-verifier's tool are such paths
    (2026-12-14): a hosted runner has neither, so a remote start that drew them would count as
    invoked for an instruction no agent could follow, and frontend-verifier's run record, written
    only on this machine, could never make it usable. Read from the text rather than listed, so a
    new brief that names a local tool is caught without registering it."""
    local = (str(Path.home()), str(Path(__file__).resolve().parent))
    return "~/" in text or any(p and p in text for p in local)


def _off_machine(fn: Callable[[dict], str | None]) -> Callable[[dict], str | None]:
    def prepare(context: dict) -> str | None:
        out = fn(context)
        return None if out is not None and names_local_path(out) else out

    return prepare


LANE_BRIEF_START = "<!-- orchestrator:lane-brief -->"
LANE_BRIEF_END = "<!-- /orchestrator:lane-brief -->"
# Workflows .github/scripts/issue_scope_parser.js SECTION_DEFS and collectSections.
SCOPE_ALIASES = frozenset({"scope", "issue scope", "why", "background", "context", "overview"})
_TASK_ALIASES = {
    "tasks",
    "task",
    "task list",
    "implementation",
    "implementation notes",
    "to do",
    "todo",
    "to-do",
}
_ACCEPTANCE_ALIASES = {
    "acceptance criteria",
    "acceptance",
    "definition of done",
    "done criteria",
}
_SECTION_BY_ALIAS = {
    alias: section
    for section, aliases in (
        ("scope", SCOPE_ALIASES),
        ("tasks", _TASK_ALIASES),
        ("acceptance", _ACCEPTANCE_ALIASES),
    )
    for alias in aliases
}
_SUMMARY_START = "<!-- auto-status-summary:start -->"
_SUMMARY_END = "<!-- auto-status-summary:end -->"
_QUOTE_PREFIX = re.compile(r"^(?:[ \t]*>[ \t]?)+")
_FENCE = re.compile(r"^\s*(```|~~~)")
_HASH_HEADING = re.compile(r"^(#{1,6})\s+\S")
_BOLD_LINE = re.compile(r"^\s*(?:\*\*|__)(.+?)(?:\*\*|__)\s*:?\s*$")
_LIST_ITEM = re.compile(r"^(\s*)([-*+]|[0-9]+[.)])\s+(.*)$")
_CHECKBOX = re.compile(r"^\[[ xX]\]\s*")
_BRIEF_BLOCK = re.compile(
    r"\r?\n\r?\n" + re.escape(LANE_BRIEF_START) + r".*?" + re.escape(LANE_BRIEF_END),
    re.S,
)


def _label(line: str) -> str:
    """The parser's stripHeadingMarkers, lower-cased: what an alias is compared with."""
    text = re.sub(r"^#{1,6}\s+", "", line.strip())
    text = re.sub(r"\s*:\s*$", "", text)
    bold = re.fullmatch(r"(?:\*\*|__)(.+)(?:\*\*|__)", text)
    if bold:
        text = bold.group(1).strip()
    return re.sub(r"\s*:\s*$", "", text).strip().lower()


def _section_end(headings: list[tuple[int, str, int, set[int]]], header: int, end: int) -> int:
    _, section, level, _ = headings[header]
    for index, next_section, _, boundary_levels in headings[header + 1 :]:
        if level in boundary_levels or (next_section and next_section != section):
            return index
    return end


def _brief_lines(brief: str) -> list[str]:
    """Keep brief lines from changing Workflows' headings, fence state or list fallbacks."""
    out = []
    for line in brief.replace("\r\n", "\n").strip().split("\n"):
        line = _QUOTE_PREFIX.sub("", line)
        line = re.sub(r"^(\s*)#{1,6}\s+", r"\1", line)
        bold = _BOLD_LINE.match(line)
        if bold:
            line = bold.group(1).strip()
        if _label(line) in _SECTION_BY_ALIAS:
            line = line.rstrip().rstrip(":") + "."
        item = _LIST_ITEM.match(line)
        if item:
            indent, marker, content = item.groups()
            line = f"{indent}{marker[:-1]}\\{marker[-1]} {_CHECKBOX.sub('', content)}"
        elif (
            _FENCE.match(line)
            or _HASH_HEADING.match(line.strip())
            or _QUOTE_PREFIX.match(line)
            or _BOLD_LINE.match(line)
        ):
            line = "\\" + line.lstrip()
        for marker in (_SUMMARY_START, _SUMMARY_END, LANE_BRIEF_START, LANE_BRIEF_END):
            line = line.replace(marker, "&lt;" + marker[1:])
        out.append(line)
    return out


def scope_with_brief(body: str, brief: str) -> str | None:
    """`body` with `brief` placed at the end of its scope section, replacing an earlier one.

    None when the active segment has no heading the parser reads as Scope.
    """
    body = body or ""
    start = body.find(_SUMMARY_START)
    end = body.find(_SUMMARY_END)
    if 0 <= start < end:
        start += len(_SUMMARY_START)
    else:
        start, end = 0, len(body)

    raw_lines = body[start:end].split("\n")
    offsets = [start]
    lines = []
    for raw_line in raw_lines:
        offset = offsets[-1]
        line = raw_line.removesuffix("\r")
        # The parser strips quotes before slicing its summary, so a partial first line
        # cannot acquire a new quote prefix at the slice boundary.
        lines.append(
            _QUOTE_PREFIX.sub("", line) if not offset or body[offset - 1] == "\n" else line
        )
        offsets.append(offset + len(raw_line) + 1)

    headings: list[tuple[int, str, int, set[int]]] = []
    fenced = False
    for i, line in enumerate(lines):
        if _FENCE.match(line):
            fenced = not fenced
            continue
        if fenced or not line.strip():
            continue
        section = _SECTION_BY_ALIAS.get(_label(line), "")
        raw_hash = _HASH_HEADING.match(line)
        level = len(raw_hash[1]) if raw_hash else 2
        explicit_hash = _HASH_HEADING.match(line.strip())
        boundary_levels = {len(explicit_hash[1])} if explicit_hash else set()
        if _BOLD_LINE.match(line):
            boundary_levels.add(2)
        if section and level <= 2:
            boundary_levels.add(level)
        if section or boundary_levels:
            headings.append((i, section, level, boundary_levels))

    scope = next((j for j, heading in enumerate(headings) if heading[1] == "scope"), None)
    if scope is None:
        return None
    scope_at = headings[scope][0]
    scope_end = _section_end(headings, scope, len(lines))
    scope_start_offset = offsets[scope_at]
    scope_end_offset = min(end, offsets[scope_end])
    scope_text = body[scope_start_offset:scope_end_offset]
    clean_scope = _BRIEF_BLOCK.sub("", scope_text)
    if scope_text != clean_scope:
        return scope_with_brief(
            body[:scope_start_offset] + clean_scope + body[scope_end_offset:], brief
        )

    tasks = next((j for j, heading in enumerate(headings) if heading[1] == "tasks"), None)
    tasks_text = (
        lines[headings[tasks][0] + 1 : _section_end(headings, tasks, len(lines))]
        if tasks is not None
        else []
    )
    if not any(line.strip() for line in tasks_text):
        # With missing Tasks, Workflows extracts Scope only up to its first list item.
        scope_lines = "\n".join(lines[scope_at + 1 : scope_end]).rstrip().split("\n")
        first_list = next((i for i, line in enumerate(scope_lines) if _LIST_ITEM.match(line)), None)
        if first_list is not None:
            scope_end = scope_at + 1 + first_list

    while scope_end > scope_at + 1 and not lines[scope_end - 1].strip():
        scope_end -= 1
    last = scope_end - 1
    offset = offsets[last] + len(raw_lines[last].removesuffix("\r"))
    newline = "\r\n" if raw_lines[last].endswith("\r") else "\n"
    block = newline.join(["", "", LANE_BRIEF_START, *_brief_lines(brief), LANE_BRIEF_END])
    return body[:offset] + block + body[offset:]


def at_decision(
    hook: str, *, target: str, repository: str, text: str, context: dict | None = None, **kw: Any
) -> dict:
    """offer() with the registered preparers; `append` is the text the lane adds on the invoke arm.

    A capability in ARM_RUNNERS has its invoke-arm text replaced by its runner's; `ran` carries
    each runner's result without the text, and `run_failed` names those that added nothing."""
    ctx = {**(context or {}), "target": target}
    if unbound_hook(hook):
        # A declared hook that binds nothing can offer nothing: no advisor call, no consult record,
        # no arm, nothing appended. closer:judge since 2026-12-12.
        return {
            "hook": hook,
            "target": target,
            "invoke": [],
            "hold": [],
            "unbound": True,
            "append": "",
        }
    runners = kw.pop("runners", ARM_RUNNERS)
    prepare = kw.pop("prepare", None) or hook_preparers(hook)
    if ctx.get("start_mode") == REMOTE_START:
        # The dispatcher adds these to a LOCAL brief in either arm; a remote start has no dispatcher
        # brief, so both arms would be identical: not applicable, no arm.
        # A brief that runs a tool on THIS machine cannot be followed on a hosted runner either.
        prepare = {
            cid: (lambda _c: None) if cid in DISPATCHER_APPLIED else _off_machine(fn)
            for cid, fn in prepare.items()
        }
    got = offer(
        hook,
        target=target,
        repository=repository,
        text=text,
        context=ctx,
        prepare=prepare,
        **kw,
    )
    payload = got.get("payload", {})
    for cid in list(got.get("invoke", [])):
        runner = runners.get(cid)
        if runner is None or cid not in payload:
            continue
        try:
            ran = runner(ctx) or {}
        except Exception as exc:  # noqa: BLE001 - a runner failure adds nothing, never stops a lane
            ran = {"status": "failed", "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        got.setdefault("ran", {})[cid] = {k: v for k, v in ran.items() if k != "text"}
        if ran.get("text"):
            payload[cid] = str(ran["text"])
        else:
            payload.pop(cid, None)
            got.setdefault("run_failed", []).append(cid)
    parts = [text for cid, text in payload.items() if cid not in DISPATCHER_APPLIED]
    if any(cid in DISPATCHER_APPLIED for cid in got.get("hold", [])):
        parts.append(PLAYBOOK_HOLD_MARKER)
    # Two capabilities that write one note together (RECOVERY_NOTES) add it once.
    got["append"] = "\n\n".join(dict.fromkeys(parts))
    # The verdict class role-triage's preparer saw (none / work_now / defer / flagged), so a start
    # with no verdict is not read as "triage said fine". A lane that keeps it in its record gives
    # the gate the observed class; without it, triage_offers reconstructs it from the corpus.
    if any(TRIAGE_CAPABILITY in got.get(k, []) for k in ("invoke", "hold", "not_applicable")):
        try:
            got["triage_class"] = triage_class(triage_verdict(target).get("action"))
        except Exception:  # noqa: BLE001 - a reader failure leaves the class unrecorded
            pass
    return got


def _record_arm(capability: str, experiment: str, *, hook: str, target: str, side: str) -> None:
    import capability_propensity as cp

    meta = {"lane_hook": hook, "arm": side, "target": target}
    try:
        if side == "invoke":
            cp.record_trigger(capability, experiment, deliverable=target, metadata=meta)
        else:
            cp.record_decline(
                capability,
                experiment,
                reason=HOLD_REASON,
                surface=hook,
                kind=HOLD_DECLINE_KIND,
                metadata=meta,
            )
    except (
        Exception
    ):  # noqa: BLE001 - a record failure is visible as a missing arm, never a lane stop
        pass


def _record_veto(capability: str, experiment: str, *, hook: str, target: str) -> None:
    """A vetoed offer: a deliberate deferral, so propensity never reads it as an ignored offer. It
    names no `arm`, so `arm_records` never counts it. Its own key, because the advice id is a hash
    of the task text: the same offer after the veto clears must still record its control arm."""
    import capability_propensity as cp

    try:
        cp.record_decline(
            capability,
            experiment,
            reason=VETO_REASON,
            surface=hook,
            kind=HOLD_DECLINE_KIND,
            metadata={"lane_hook": hook, "target": target, "disposition": "vetoed"},
            idempotency_key=f"veto:{hook}:{capability}:{experiment}",
        )
    except Exception:  # noqa: BLE001 - a record failure never stops a lane
        pass


def arm_records(
    hook: str,
    capability: str,
    *,
    ledger: dict | None = None,
    since: int = 0,
    epoch: int | None = None,
) -> list[dict]:
    """Every arm assignment of this capability at this hook, first per target (intention to treat).

    The arm is a pure function of (hook, capability, target), so a target offered again on a later
    attempt lands in the same arm; its first assignment is when the comparison starts counting.
    `since` drops assignments before it BEFORE the first-per-target choice, so a reader whose
    evidence starts later (frontend-verifier's run record) sees a target's first assignment after
    it; the comparisons pass nothing and keep intention to treat. `epoch` replaces the pair's
    ARM_EPOCHS (0 reads every assignment, for an arrival rate, which no arm changes)."""
    caps = ledger if ledger is not None else capabilities.load_declared(capabilities.REG)
    row = caps.get(capability) or {}
    latest: dict[str, dict] = {}
    epoch = ARM_EPOCHS.get((hook, capability), 0) if epoch is None else epoch
    for event in row.get("event_history") or []:
        meta = event.get("metadata") or {}
        if meta.get("lane_hook") != hook or meta.get("arm") not in ("invoke", "hold"):
            continue
        if int(event.get("timestamp") or 0) < max(epoch, since):
            continue  # before the restart (a different intervention) or before the reader's start
        target = str(meta.get("target") or "")
        if not target:
            continue
        ts = int(event.get("timestamp") or 0)
        if (
            target not in latest or ts < latest[target]["ts"]
        ):  # the first assignment starts the clock
            latest[target] = {"target": target, "arm": meta["arm"], "ts": ts}
    return sorted(latest.values(), key=lambda r: r["ts"])


CLOSER_MET = "met"
CLOSER_NOT_MET = frozenset({"followup", "parked"})
# A `followup` whose remainder the closer's judge labelled "evidence" (closer-core writes
# `followup_kind` on the outcome row since 2026-12-11): the code was judged delivered and only a
# production run or observation is left, which park triage collects. On 2026-12-10, 9 of the 18
# issues failing closer:revive and closer:triage:converge were this case, scored as failures, so
# those rates measured the issue shape more than the decision. Rows without the field (older, or a
# remainder the judge did not label) keep the old reading.
CLOSER_EVIDENCE_FOLLOWUP = "evidence"


def _disposition_reader(
    path: Path | None,
    success: frozenset[str],
    failure: frozenset[str],
    *,
    evidence_followup_met: bool = False,
) -> Callable[[str, int], bool | None]:
    """The first disposition in `success` or `failure` recorded for the issue at or after `since`.
    With `evidence_followup_met`, a `followup` whose row says `followup_kind: evidence` reads as
    `met` (see CLOSER_EVIDENCE_FOLLOWUP)."""
    log = Path(path or _state_dir() / "closer-core" / "outcomes.jsonl")
    rows: dict[str, list[tuple[float, str]]] = {}
    with log.open() as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            disposition = str(row.get("disposition") or "")
            if (
                evidence_followup_met
                and disposition == "followup"
                and row.get("followup_kind") == CLOSER_EVIDENCE_FOLLOWUP
            ):
                disposition = CLOSER_MET
            rows.setdefault(str(row.get("issue") or ""), []).append(
                (float(row.get("ts") or 0), disposition)
            )

    def read(target: str, since: int) -> bool | None:
        for _, disposition in sorted(r for r in rows.get(target, []) if r[0] >= since):
            if disposition in success:
                return True
            if disposition in failure:
                return False
        return None

    return read


def closer_outcome(path: Path | None = None) -> Callable[[str, int], bool | None]:
    """The closer's own disposition for an issue after `since`, from its outcome log
    ($ORCH_STATE_DIR/closer-core/outcomes.jsonl): `met` -> True; `followup` or `parked` (the repair
    did not finish the issue; the remainder was filed or parked) -> False, except a follow-up whose
    remainder the judge labelled evidence-only, which is the code delivered -> True; `obsolete`, or
    nothing yet -> None (unjudged, never a failure). Read-only.

    Why not the Brain's durability label: until 2026-12-10 closer-core wrote `durable` on every
    closure row at record time (738 of 738), so it was a constant, not a rate; durability_sweep now
    judges new closure rows, and that label lands days later. The disposition is
    the lane's own verdict, written when it closes the issue, and it varies at the repair point
    (2026-11-01..29: of 294 repaired issues, 181 met, 80 follow-up, 8 parked)."""
    return _disposition_reader(
        path, frozenset({CLOSER_MET}), CLOSER_NOT_MET, evidence_followup_met=True
    )


# A salvage (closer pr-final, judge's call `salvage`) is a different job from a repair: the agent
# reduces a stalled PR to its finished part so that part can merge, and the closer files the rest.
# A salvage that WORKS therefore ends `followup` as often as `met` (88 salvaged issues in the closer's
# rounds log to 2026-12-06: 28 met, 26 follow-up, 21 parked, 2 obsolete, 11 not yet recorded), so the
# repair reader would score half its successes as failures. Here both mean the finished part merged;
# `parked` means it did not reach green and the judge's fallback parked the issue.
SALVAGE_MERGED = frozenset({"met", "followup"})
SALVAGE_FAILED = frozenset({"parked"})


def salvage_outcome(path: Path | None = None) -> Callable[[str, int], bool | None]:
    """closer:salvage's outcome: did the salvaged part merge (`met` or `followup`) or not (`parked`)."""
    return _disposition_reader(path, SALVAGE_MERGED, SALVAGE_FAILED)


# closer:stall asks whether the stalled PR got unstuck and MERGED. `met` and `followup` both mean it
# merged (a follow-up files what it left unmet); `parked` means it never did. `obsolete` is unjudged:
# the closer records it both for a judge closing the stalled PR and for an issue that was truly no
# longer wanted, and the log cannot tell them apart. 30 days to 2026-12-07, the 128 stalled PRs that
# reached a continuation: 82 met, 22 follow-up, 11 parked, 2 obsolete, 11 not yet recorded.
STALL_MERGED = frozenset({"met", "followup"})
STALL_FAILED = frozenset({"parked"})


def stall_outcome(path: Path | None = None) -> Callable[[str, int], bool | None]:
    """closer:stall's outcome: did the stalled PR merge (`met`/`followup`) or park (`parked`)."""
    return _disposition_reader(path, STALL_MERGED, STALL_FAILED)


# closer:judge (2026-12-10) needs truth the judge did not write. The closer's disposition IS the
# judge's ruling there (`close` -> met, `followup` -> followup), so closer_outcome would score a review
# that makes the judge catch more gaps as a LOSS (fewer met) and `decide` would retire it. Instead:
#   met      -> the merged PR stayed durable: durability_sweep's label on the PR's OWN merged Brain runs
#               (`broke_later`/`reverted` False, `durable` True; unjudgeable, pending, or a failure class
#               in feedback.LEARNING_EXCLUDED_FAILURE_CLASSES is unknown). Not the closer-core
#               issue_closure row: closer-core writes `durable` there when it records the row, with
#               `merged` unset, so the sweep never judges it (738 of 738 read `durable` on 2026-12-10).
#   followup -> the gaps were real: the follow-up issue the judge filed (closer rounds journal,
#               `item["followup"]`, either route) was later closed by a merged PR (`met` or `followup`)
#               -> True; closed `obsolete` (nothing was needed) -> False; parked or still open -> unknown.
#   parked, obsolete, nothing yet -> unknown, never a failure.
# The close side matures slowly and rarely fails: the sweep's grace is 7 days, and 30-90 days before
# 2026-12-10 merged runs read 114 broke_later against 3,309 durable (~3%).
JUDGE_DURABLE = frozenset({"durable"})
JUDGE_BROKE = frozenset({"broke_later", "reverted"})
FOLLOWUP_DELIVERED = frozenset({"met", "followup"})
FOLLOWUP_UNNEEDED = frozenset({"obsolete"})
_MOVED_TO = re.compile(r"moved to #(\d+)")


def _closer_rows(
    path: Path | None, *, report_source_failures: bool = False
) -> dict[str, list[dict]]:
    log = Path(path or _state_dir() / "closer-core" / "outcomes.jsonl")
    rows: dict[str, list[dict]] = {}
    if not report_source_failures and not log.exists():
        return rows
    with log.open() as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                if report_source_failures and line.strip():
                    raise
                continue
            rows.setdefault(str(row.get("issue") or ""), []).append(row)
    for found in rows.values():
        found.sort(key=lambda r: float(r.get("ts") or 0))
    return rows


def _followups_filed(
    path: Path | None, *, report_source_failures: bool = False
) -> dict[str, list[tuple[float, int, str]]]:
    """target -> [(round time, follow-up issue number, route)] from the closer's rounds journal."""
    log = Path(path or _state_dir() / "closer-core" / "rounds.jsonl")
    out: dict[str, list[tuple[float, int, str]]] = {}
    if not report_source_failures and not log.exists():
        return out  # no journal: only the disposition rule can name a follow-up
    with log.open() as fh:
        for line in fh:
            if '"followup"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                if report_source_failures:
                    raise
                continue
            stamp = _iso_ts(row.get("ts")) or 0.0
            for item in row.get("items") or []:
                number = item.get("followup") if isinstance(item, dict) else None
                if isinstance(number, int) and item.get("target"):
                    out.setdefault(str(item["target"]), []).append(
                        (stamp, number, str(item.get("route") or "followup"))
                    )
    return out


def _merge_durability(
    db: Path | None, *, report_source_failures: bool = False
) -> Callable[[str, int], bool | None]:
    """(repo, PR) -> the sweep's verdict on that PR's own merged Brain runs."""
    import sqlite3

    import feedback

    excluded = set(feedback.LEARNING_EXCLUDED_FAILURE_CLASSES)
    db_path = Path(db or feedback.DB_PATH)
    try:
        con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    except (sqlite3.Error, OSError) as exc:
        if report_source_failures:
            raise RuntimeError(f"Brain SQLite open failure ({db_path}): {exc}") from exc
        if not isinstance(exc, sqlite3.Error):
            raise
        return lambda repo, pr: None  # the Brain unread: every close is unknown, never a failure

    def read(repo: str, pr: int) -> bool | None:
        try:
            return _verdict(repo, pr)
        except sqlite3.Error as exc:
            if report_source_failures:
                raise RuntimeError(f"Brain SQLite query failure for {repo}#{pr}: {exc}") from exc
            return None

    def _verdict(repo: str, pr: int) -> bool | None:
        labels = {
            str(durability)
            for durability, failure in con.execute(
                "SELECT o.durability, o.failure_class FROM runs r JOIN outcomes o "
                "ON o.run_id = r.run_id WHERE o.merged = 1 AND (r.target = ? "
                "OR (r.pr_number = ? AND r.target LIKE ?))",
                (f"{repo}#{pr}", pr, f"{repo}#%"),
            )
            if failure not in excluded
        }
        if labels & JUDGE_BROKE:
            return False
        if labels & JUDGE_DURABLE:
            return True
        return None

    return read


def judge_outcome(
    path: Path | None = None,
    *,
    rounds_path: Path | None = None,
    db: Path | None = None,
    report_source_failures: bool = False,
) -> Callable[[str, int], bool | None]:
    """closer:judge's outcome, from truth the judge did not write (see the block above)."""
    try:
        rows = _closer_rows(path, report_source_failures=report_source_failures)
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        if report_source_failures:
            raise RuntimeError(f"closer outcomes journal: {exc}") from exc
        raise
    try:
        filed = _followups_filed(rounds_path, report_source_failures=report_source_failures)
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        if report_source_failures:
            raise RuntimeError(f"closer rounds journal: {exc}") from exc
        raise
    durable = _merge_durability(db, report_source_failures=report_source_failures)

    def followup_number(target: str, row: dict, since: int) -> tuple[int, str] | None:
        """The follow-up issue the judge filed for this target, and its route."""
        for stamp, number, route in sorted(filed.get(target, [])):
            if stamp >= since:
                return number, route
        moved = _MOVED_TO.search(str(row.get("rule") or ""))
        return (int(moved.group(1)), "followup") if moved else None

    def read(target: str, since: int) -> bool | None:
        first = next((r for r in rows.get(target, []) if float(r.get("ts") or 0) >= since), None)
        if first is None:
            return None
        repo = target.rsplit("#", 1)[0]
        disposition = first.get("disposition")
        if disposition == CLOSER_MET:
            pr = first.get("pr")
            return durable(repo, int(pr)) if isinstance(pr, int) else None
        if disposition != "followup":
            return None  # parked or obsolete: no truth about the ruling
        found = followup_number(target, first, since)
        if found is None:
            return None
        # The route does not decide it: a backlog follow-up that someone later closed with a merged PR
        # had real gaps too (4 of the 8 backlog follow-ups judged with a review by 2026-12-10).
        for later in rows.get(f"{repo}#{found[0]}", []):
            if later.get("disposition") in FOLLOWUP_DELIVERED and later.get("pr"):
                return True
            if later.get("disposition") in FOLLOWUP_UNNEEDED:
                return False
        return None

    return read


# closer:pre-merge's outcome (pre-registered 2026-12-12, CHECKPOINT-restart-rac.md): the issue DELIVERED.
#   True  -> the closer recorded it met after the arm, no post-merge recheck for the issue since the arm
#            reproduced a failure on main's tip, and no not-met disposition followed within 14 days;
#   False -> the closer's disposition is not met (follow-up or parked), or a reproduced post-merge FAIL,
#            or a not-met disposition within 14 days of the met one;
#   None  -> nothing recorded yet, `obsolete`, or the 14 days have not passed.
# Every outcome, success or failure, stays None until the same 14-day window has closed (from the
# assignment for a not-met disposition, from `met_at` for a met one): failures used to count at 48 h
# while successes waited 14 days, so compare() judged recent failures into results[:56] while
# contemporaneous successes were still pending and preregistered_readout() froze that skewed pool.
PREMERGE_REOPEN_WINDOW_S = 14 * 86400


def _counted_met(row: dict) -> bool:
    """The disposition rule closer_outcome scores as met: `met`, or a follow-up the judge labelled
    evidence-only (CLOSER_EVIDENCE_FOLLOWUP). premerge_outcome matures each one the same way."""
    disposition = row.get("disposition")
    return disposition == CLOSER_MET or (
        disposition == "followup" and row.get("followup_kind") == CLOSER_EVIDENCE_FOLLOWUP
    )


def premerge_outcome(
    path: Path | None = None, *, post_merge: list[dict] | None = None, now: float | None = None
) -> Callable[[str, int], bool | None]:
    base = closer_outcome(path)
    rows = _closer_rows(path)
    clock = time.time() if now is None else float(now)
    if post_merge is None:
        import runtime_ac_gate

        post_merge = runtime_ac_gate._post_merge_rows(0, int(clock))

    def read(target: str, since: int) -> bool | None:
        got = base(target, since)
        if got is not True:
            # A failure matures on the same clock as a success: it counts only once an assignment
            # made with it could have shown a matured success, never at 48 h alone.
            if got is False and clock < since + PREMERGE_REOPEN_WINDOW_S:
                return None
            return got
        # Evidence recorded after `clock` is not visible to a review taken at `clock`.
        failed = any(
            r.get("issue") == target
            and since <= int(r.get("created_ts") or 0) <= clock
            and r.get("result") == "FAIL"
            and (r.get("main_tip") or {}).get("verdict") == "reproduces"
            for r in post_merge
        )
        later = [r for r in rows.get(target, []) if since <= float(r.get("ts") or 0) <= clock]
        met_at = next((float(r.get("ts") or 0) for r in later if _counted_met(r)), None)
        if met_at is None:
            return None
        failed = failed or any(
            met_at < float(r.get("ts") or 0) <= met_at + PREMERGE_REOPEN_WINDOW_S
            and r.get("disposition") in CLOSER_NOT_MET
            and not _counted_met(r)
            for r in later
        )
        if clock < met_at + PREMERGE_REOPEN_WINDOW_S:
            return None  # the window is still open: neither the success nor its failure counts yet
        return False if failed else True

    return read


OUTCOME_READERS: dict[str, Callable[[], Callable[[str, int], bool | None]]] = {
    "closer": closer_outcome,
    # An issue the opener starts is finished by the closer, so its outcome is the same disposition,
    # read after the start (2026-12-03, `opener:start`).
    "opener": closer_outcome,
}


def break_rerun_outcome() -> Callable[[str, int], bool | None]:
    """deliberate-break-verifier at closer:repair: the same issue's next merge-time verdict, re-run
    against the flagged delivery's pre-delivery code, is PASS with no hollow nodes."""
    import break_premerge

    return break_premerge.rerun_outcome()


CAPABILITY_OUTCOME_READERS: dict[
    tuple[str, str], Callable[[], Callable[[str, int], bool | None]]
] = {
    DBV_RESTART: break_rerun_outcome,
}

# A hook whose success differs from its lane's. Consulted before OUTCOME_READERS.
HOOK_OUTCOME_READERS: dict[str, Callable[[], Callable[[str, int], bool | None]]] = {
    "closer:salvage": salvage_outcome,
    "closer:stall": stall_outcome,
    CLOSER_JUDGE_HOOK: judge_outcome,
    CLOSER_PRE_MERGE_HOOK: premerge_outcome,
}


# ---- role-triage's gate criterion `role_disagreement`, counted (owner decision 2026-12-08) -------
#
# role-triage's gate named `role_disagreement` as an observation "the causal record cannot supply",
# so the gate could never read ready. Since #1608 it can be counted: every issue triage flagged
# (needs_scope / skip / monitor) that the opener starts anyway is a disagreement between triage and
# the opener, and the closer records its outcome. The criterion asks whether triage's flag PREDICTS
# a worse outcome: flagged starts against unflagged starts, on the lane's own outcome reader.
#
# The population is the opener's own record of the decision: each round's item for a LOCAL start
# carries `lane_hook` with the capabilities drawn into an arm (`invoke`/`hold`: the preparer applied,
# so triage flagged the issue) and those `not_applicable` (it did not). Both sides come from that one
# log, filtered by one window, so the measured and the draining populations are the same rows. First
# offer per target (intention to treat, as `arm_records`). Only the invoke arm counts as flagged:
# it applied TRIAGE_BLOCK. The hold arm withheld that block, so pooling it into flagged (2026-12-08)
# could mark the gate predictive from invoke-arm harm or hold-arm noise while flags had no power on
# untreated starts (#1635).
#
# UNTRIAGED IS NOT UNFLAGGED (2026-12-09). The preparer returns nothing both when triage judged an
# issue work_now/defer and when triage had never seen it, so both read `not_applicable`. 10 of the
# first 13 not-flagged starts after #1608, and 148 of 264 first local starts in the 30 days before
# it, had no verdict at all: triage runs hourly over priority-labelled issues, and the opener starts
# a median ~14 min after filing. So the unflagged side counts only starts whose verdict at the start
# was work_now or defer; a start with no verdict is `untriaged`, excluded from both rates and
# COUNTED in the line. The class is the one the start saw: `lane_hook.triage_class` when the lane
# recorded it (at_decision returns it), else the same corpus reading triage_verdict does, at the
# round's start time.
TRIAGE_DISAGREEMENT_HOOK = "opener:start"
TRIAGE_CAPABILITY = "role-triage"


def opener_rounds_path() -> Path:
    return _state_dir() / "opener-core" / "rounds.jsonl"


def _iso_ts(value: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _round_start(row: dict, fallback: float) -> float:
    """The round's start (its id, `20261209T014609Z`); its `ts` is when the round ENDED."""
    try:
        stamp = datetime.strptime(str(row.get("round") or ""), "%Y%m%dT%H%M%SZ")
    except ValueError:
        return fallback
    return stamp.replace(tzinfo=timezone.utc).timestamp()


TRIAGE_SIDES = ("flagged", "unflagged", "untriaged", "withheld")
TRIAGE_KNOWN_CLASSES = frozenset({"none", "work_now", "defer", "flagged"})


def triage_offers(
    *,
    since: float,
    path: Path | None = None,
    corpus: Path | None = None,
    capability: str = TRIAGE_CAPABILITY,
) -> list[dict]:
    """First offer per target of `capability` at a local opener start since `since`:
    {target, ts, side}, side one of TRIAGE_SIDES. Raises OSError when the rounds log, or the triage
    corpus a not-flagged start must be classified from, cannot be read (unmeasured, never zero)."""
    raw = _first_offers(since=since, path=path, capability=capability)
    pending = [r for r in raw if not r["flagged"] and r["recorded"] is None]
    index = triage_verdict_index(since=since, path=corpus) if pending else {}
    out = []
    for r in raw:
        if r["flagged"]:
            side = "flagged"
        else:
            cls = r["recorded"] or verdict_at(index, r["target"], r["at"])
            if r["arm"] == "hold":
                # Hold withheld TRIAGE_BLOCK; a known verdict (including flagged) is not untriaged.
                # verdict_at's "none" means no corpus verdict, not the lane-recorded class "none".
                side = (
                    "withheld"
                    if r["recorded"] is not None or cls in ("work_now", "defer", "flagged")
                    else "untriaged"
                )
            else:
                side = "unflagged" if cls in ("work_now", "defer") else "untriaged"
        out.append({"target": r["target"], "ts": r["ts"], "side": side})
    return out


def _first_offers(*, since: float, path: Path | None, capability: str) -> list[dict]:
    first: dict[str, dict] = {}
    needle = f'"{capability}"'
    with Path(path or opener_rounds_path()).open(encoding="utf-8") as fh:
        for line in fh:
            if needle not in line:  # cheap pre-filter: most rounds carry no lane_hook at all
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            ts = _iso_ts(row.get("ts")) if isinstance(row, dict) else None
            if ts is None or ts < since:
                continue
            for item in row.get("items") or []:
                if not isinstance(item, dict) or not isinstance(item.get("lane_hook"), dict):
                    continue
                hook: dict[str, Any] = item["lane_hook"]
                target = str(item.get("target") or "")
                if not target:
                    continue
                if capability in (hook.get("invoke") or []):
                    flagged, arm = True, "invoke"
                elif capability in (hook.get("hold") or []):
                    flagged, arm = False, "hold"  # classified by verdict, never invoke-flagged
                elif capability in (hook.get("not_applicable") or []):
                    flagged, arm = False, "na"
                else:
                    continue  # declined or not bound: triage was not consulted for this start
                recorded = hook.get("triage_class")
                if recorded not in TRIAGE_KNOWN_CLASSES:
                    recorded = None
                if target not in first or ts < first[target]["ts"]:
                    first[target] = {
                        "target": target,
                        "ts": ts,
                        "at": _round_start(row, ts),
                        "flagged": flagged,
                        "arm": arm,
                        "recorded": recorded,
                    }
    return sorted(first.values(), key=lambda r: r["ts"])


def triage_disagreement(
    *,
    min_judged: int,
    min_gap: float,
    window_days: int,
    now: float | None = None,
    path: Path | None = None,
    corpus: Path | None = None,
    outcome: Callable[[str, int], bool | None] | None = None,
) -> dict:
    """Do triage's flags predict worse outcomes at opener:start? Four states, each with its line:

    unmeasured     - the opener's log, the triage corpus or the outcome log cannot be read;
    short          - fewer than `min_judged` judged starts on either side: "unmet: N of M judged"
                     (with "no start had a work_now/defer or flagged verdict yet" when every start
                     in the window was untriaged);
    not_predictive - both sides measured, flagged success NOT lower by `min_gap`: unmet, both rates;
    predictive     - flagged success strictly lower than unflagged, by at least `min_gap`: met.

    A start is judged only after JUDGE_AFTER_HOURS (the closer records `met` sooner than a failure).
    The thresholds are passed in by the gate from its own declared criteria, so the check and its
    line read one value."""
    now = time.time() if now is None else now
    since = now - window_days * 86400
    out: dict[str, Any] = {
        "min_judged": min_judged,
        "min_gap": min_gap,
        "window_days": window_days,
    }
    try:
        offers = triage_offers(since=since, path=path, corpus=corpus)
        reader = (
            outcome
            or (
                HOOK_OUTCOME_READERS.get(TRIAGE_DISAGREEMENT_HOOK)
                or OUTCOME_READERS[TRIAGE_DISAGREEMENT_HOOK.split(":", 1)[0]]
            )()
        )
    except (OSError, KeyError) as exc:
        what = getattr(exc, "filename", None) or str(exc)[:160]  # name the file, never cut it
        return {
            **out,
            "state": "unmeasured",
            "met": None,
            "line": f"unmeasured: {type(exc).__name__}: {what}",
        }
    cutoff = now - JUDGE_AFTER_HOURS * 3600
    sides: dict[str, dict[str, Any]] = {
        side: {"starts": 0, "judged": 0, "success": 0, "maturing": 0} for side in TRIAGE_SIDES
    }
    for offer_row in offers:
        tally = sides[offer_row["side"]]
        tally["starts"] += 1
        if offer_row["side"] in ("untriaged", "withheld"):
            continue  # counted, never judged: no prediction arm or block withheld at start
        if offer_row["ts"] > cutoff:
            tally["maturing"] += 1
            continue
        try:
            result = reader(offer_row["target"], int(offer_row["ts"]))
        except Exception:  # noqa: BLE001 - an unreadable outcome stays unjudged
            result = None
        if result is not None:
            tally["judged"] += 1
            tally["success"] += int(result)
    flagged, unflagged, untriaged, withheld = (sides[side] for side in TRIAGE_SIDES)
    for tally in (flagged, unflagged):
        tally["rate"] = tally["success"] / tally["judged"] if tally["judged"] else None
    out.update(
        flagged=flagged,
        unflagged=unflagged,
        untriaged={"starts": untriaged["starts"]},
        withheld={"starts": withheld["starts"]},
    )
    window = (
        f"window {window_days} d; {flagged['starts']} flagged / {unflagged['starts']} "
        f"triaged-unflagged / {untriaged['starts']} untriaged / {withheld['starts']} withheld "
        f"starts, {flagged['maturing'] + unflagged['maturing']} maturing; untriaged (no verdict "
        f"at the start) and withheld (hold arm) excluded"
    )
    if min(flagged["judged"], unflagged["judged"]) < min_judged:
        out.update(state="short", met=False, measured=False)
        only_untriaged = (
            "; no start had a work_now/defer or flagged verdict yet"
            if untriaged["starts"]
            and not flagged["starts"] + unflagged["starts"] + withheld["starts"]
            else ""
        )
        out["line"] = (
            f"unmet: {flagged['judged']} of {min_judged} judged flagged starts "
            f"(unflagged {unflagged['judged']} of {min_judged}); {window}{only_untriaged}"
        )
        return out
    gap = round(unflagged["rate"] - flagged["rate"], 9)  # rounded: 0.9 - 0.8 must equal 0.1
    out["gap"] = gap
    rates = (
        f"flagged {flagged['success']}/{flagged['judged']} = {flagged['rate']:.0%} vs unflagged "
        f"{unflagged['success']}/{unflagged['judged']} = {unflagged['rate']:.0%}"
    )
    # Strictly lower AND by at least min_gap: equal rates predict nothing, whatever the bound.
    need = f"needs >= {round(min_gap * 100)} lower" if min_gap > 0 else "needs > 0 lower"
    if gap > 0 and gap >= min_gap:
        out.update(state="predictive", met=True, measured=True)
        out["line"] = (
            f"met: triage's flags predict worse outcomes, {rates} ({round(gap * 100)} points "
            f"lower, {need}); {window}"
        )
    else:
        out.update(state="not_predictive", met=False, measured=True)
        out["line"] = (
            f"unmet: triage's flags do not predict worse outcomes, {rates} (gap "
            f"{round(gap * 100)} points, {need}); {window}"
        )
    return out


# ---- Where the next hook belongs: closer decision points that fail above baseline (FYI) ----------
#
# WHY (owner, 2026-11-29). A hook is worth placing where work FAILS more often than the lane's norm and
# no capability is offered yet. pattern_miner cannot find those points: its contract needs research-
# subject identity (spec hash, base sha, subject arms) that lane records do not carry, and inventing it
# would corrupt mining (0 of 4,933 events accepted). This reads the closer's own rounds and dispositions.
#
# It is a DEMAND signal, not a cause: work that reaches a repair or a salvage was already struggling, so
# such points sit above baseline by construction. It says where a capability would meet failing work,
# not that the point causes the failure. The three corrections it applies (review of the first draft):
#   overlap   - one issue passes several points; every row counts DISTINCT issues and prints the share
#               of its failing issues already listed in rows above it, so rows are never summed;
#   baseline  - a row is listed only with >= GAP_MIN_JUDGED judged issues and a not-met rate above the
#               lane's baseline by 2 standard errors; rows rank by failures in excess of baseline;
#   infra     - states, waits, errors, holds and outcome-recording actions are not decision points
#               (GAP_NON_DECISION), and infra reasons inside decision actions are dropped (GAP_INFRA).
# Bound points are SHOWN with their capabilities, never hidden (binding prioritises, never conceals).
#
# Expiry: if no new `<lane>:<decision>` binding cites this list by GAP_EXPIRES, remove it; the header
# prints the date, so the stop rule is visible where the list is read.

GAP_WINDOW_DAYS = 30
GAP_MIN_JUDGED = 20
GAP_EXPIRES = "2026-12-27"
GAP_NON_DECISION = frozenset(
    {
        "complete", "deferred", "skip-held", "error", "probe", "probe-unreadable", "await-verdict",
        "close-met", "close-pass", "orphan-close", "merge", "repair-merge", "repair-pr-close",
        "starved", "judge-failed", "judge-unusable", "request-verify", "rerequest-verify",
        "followup",  # records the follow-up disposition itself: 95% "not met" by definition
    }
)  # fmt: skip
GAP_NON_DECISION_PREFIXES = ("wait-", "collect:", "host:")
GAP_INFRA = re.compile(
    r"REST allowance|rate.?limit|machine load|hold label|time budget|provision failed",
    re.IGNORECASE,
)
GAP_HOOK_FOR_ACTION = {"repair-dispatch": "closer:repair"}


def _gap_reason(text: str) -> str:
    text = re.sub(r"[\w.-]+/[\w.-]+#\d+", "<ref>", text or "")
    text = re.sub(r"#\d+", "#<n>", text)
    text = re.sub(r"\b[0-9a-f]{7,40}\b", "<sha>", text)
    text = re.sub(r"\b\d+(?:\.\d+)?\b", "<n>", text)
    return " ".join(text.split())[:80]


def _gap_ts(value: Any) -> float:
    if isinstance(value, int | float):
        return float(value) if math.isfinite(value) else 0.0  # NaN/inf: outside every window
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _is_decision(action: str) -> bool:
    return (
        bool(action)
        and action not in GAP_NON_DECISION
        and not action.startswith(GAP_NON_DECISION_PREFIXES)
    )


def failure_gaps(
    *,
    now: float | None = None,
    rounds_path: Path | None = None,
    outcome: Callable[[str, int], bool | None] | None = None,
    bindings: dict[str, list[str]] | None = None,
) -> dict:
    """Closer decision points whose issues end `not met` above the lane's baseline. Read-only."""
    now = time.time() if now is None else now
    since = now - GAP_WINDOW_DAYS * 86400
    path = Path(rounds_path or _state_dir() / "closer-core" / "rounds.jsonl")
    read = outcome or closer_outcome()
    bindings = bound_hooks() if bindings is None else bindings
    first_seen: dict[str, float] = {}
    at_point: dict[str, dict[str, float]] = {}
    reasons: dict[str, dict[str, set[str]]] = {}
    unreadable = 0  # printed with the result: a dropped record is disclosed, never silent
    with path.open() as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                unreadable += line.strip() != ""
                continue
            if not isinstance(row, dict):
                unreadable += 1
                continue
            ts = _gap_ts(row.get("ts"))
            if ts < since:
                continue
            before: dict[str, str] = {}  # the target's previous action in THIS round
            for item in row.get("items") or []:
                target, action = item.get("target"), str(item.get("action") or "")
                if not target:
                    continue
                first_seen[target] = min(ts, first_seen.get(target, ts))
                reason = str(item.get("reason") or item.get("error") or "")
                prev, before[target] = before.get(target), action
                if not reason and prev:
                    # A decision written without its reason (closer-core park triage's `revive` until
                    # 2026-12-10) is labelled by the step that led to it in the same round, so the row
                    # names its trigger and '(no reason)' is left only for a record with neither.
                    reason = f"(unrecorded) after {prev}"
                if not _is_decision(action) or GAP_INFRA.search(reason):
                    continue
                seen = at_point.setdefault(action, {})
                seen[target] = min(ts, seen.get(target, ts))
                reasons.setdefault(action, {}).setdefault(_gap_reason(reason), set()).add(target)
    judged = {t: read(t, int(ts)) for t, ts in first_seen.items()}
    judged = {t: ok for t, ok in judged.items() if ok is not None}
    if not judged:
        return {
            "status": "unmeasured",
            "baseline": None,
            "judged": 0,
            "rows": [],
            "unreadable": unreadable,
        }
    base = sum(not ok for ok in judged.values()) / len(judged)
    rows: list[dict[str, Any]] = []
    for action, targets in at_point.items():
        verdicts = {t: read(t, int(ts)) for t, ts in targets.items()}
        verdicts = {t: ok for t, ok in verdicts.items() if ok is not None}
        n = len(verdicts)
        failing = {t for t, ok in verdicts.items() if not ok}
        if n < GAP_MIN_JUDGED:
            continue
        rate = len(failing) / n
        # strictly above, then by 2 SE: at a 0% or 100% baseline the SE is 0 and equal is not above
        if rate <= base or rate - base < 2 * math.sqrt(base * (1 - base) / n):
            continue
        hook = GAP_HOOK_FOR_ACTION.get(action, f"closer:{action}")
        top = sorted(reasons[action].items(), key=lambda kv: (-len(kv[1]), kv[0]))[:2]
        rows.append(
            {
                "action": action,
                "hook": hook,
                "judged": n,
                "not_met": len(failing),
                "rate": rate,
                "excess": len(failing) - n * base,
                "bound": bindings.get(hook, []),
                "reasons": [(r, len(t)) for r, t in top],
                "_failing": failing,
            }
        )
    rows.sort(key=lambda r: (-r["excess"], r["action"]))
    above: set[str] = set()
    for row in rows:
        failing = row.pop("_failing")
        row["shared_above"] = len(failing & above) / len(failing) if failing else 0.0
        above |= failing
    return {
        # `incomplete`: measured, but some rounds lines could not be read (count beside it)
        "status": "incomplete" if unreadable else "ok",
        "baseline": base,
        "judged": len(judged),
        "rows": rows,
        "unreadable": unreadable,
    }


def format_gaps(out: dict) -> list[str]:
    if out["status"] not in ("ok", "incomplete"):
        return [f"lane failure gaps: unmeasured ({out.get('detail') or 'no judged closer issue'})"]
    head = (
        f"lane failure gaps (closer, {GAP_WINDOW_DAYS} d; where failing work meets a decision, not "
        f"its cause; expires {GAP_EXPIRES} unless a binding cites it): baseline "
        f"{out['baseline']:.0%} not met over {out['judged']} judged issues"
    )
    if out.get("unreadable"):
        head += f"; {out['unreadable']} unreadable rounds line(s) skipped"

    if not out["rows"]:
        return [head, "  no closer decision point fails above baseline"]
    lines = [head]
    for r in out["rows"]:
        bound = f"bound: {', '.join(r['bound'])}" if r["bound"] else "UNBOUND"
        why = "; ".join(f"'{text or '(no reason)'}' ({n})" for text, n in r["reasons"])
        lines.append(
            f"  {r['hook']} ({r['action']}): {r['rate']:.0%} not met of {r['judged']} judged "
            f"(+{100 * (r['rate'] - out['baseline']):.0f} pts, {r['excess']:.0f} more than baseline); "
            f"{bound}; {r['shared_above']:.0%} of its failing issues also in rows above; "
            f"top reasons (issues seen): {why}"
        )
    return lines


def gaps_report(**kw: Any) -> dict:
    """failure_gaps + its lines; an unreadable source prints `unmeasured`, never an empty list."""
    try:
        out = failure_gaps(**kw)
    except OSError as exc:
        out = {"status": "unmeasured", "rows": [], "detail": f"{type(exc).__name__}: {exc}"[:160]}
    return {**out, "lines": format_gaps(out)}


def _takes_now(fn: Callable) -> bool:
    import inspect

    try:
        return "now" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def compare(
    hook: str,
    capability: str,
    *,
    outcome: Callable[[str, int], bool | None] | None = None,
    ledger: dict | None = None,
    now: float | None = None,
    report_source_failures: bool = False,
) -> dict:
    """Compare arms on the lane's own outcome, counting recent assignments as `maturing`.

    With report_source_failures, unavailable judge sources make the comparison unmeasured
    when there are assignments to score.
    """
    lane = hook.split(":", 1)[0]
    out: dict[str, Any] = {"hook": hook, "capability": capability}
    records = arm_records(hook, capability, ledger=ledger) if report_source_failures else None
    try:
        reader = outcome
        if reader is None and records != []:
            factory: Callable[..., Callable[[str, int], bool | None]] = (
                CAPABILITY_OUTCOME_READERS.get((hook, capability))
                or HOOK_OUTCOME_READERS.get(hook)
                or OUTCOME_READERS[lane]
            )
            # A reader that matures outcomes by a clock reads the comparison's clock, so a review
            # taken at `now` never counts evidence or maturity from after it.
            if report_source_failures and factory is judge_outcome:
                reader = factory(report_source_failures=True)
            else:
                reader = factory(now=now) if now is not None and _takes_now(factory) else factory()
    except Exception as exc:  # noqa: BLE001
        return {**out, "unmeasured": f"no outcome reader: {exc}"}
    arms = {"invoke": [0, 0, 0, 0], "hold": [0, 0, 0, 0]}  # assigned, judged, success, maturing
    ordered: dict[str, list[bool]] = {"invoke": [], "hold": []}  # judged results, assignment order
    cutoff = (time.time() if now is None else now) - JUDGE_AFTER_HOURS * 3600
    if records is None:
        records = arm_records(hook, capability, ledger=ledger)
    for rec in records:
        tally = arms[rec["arm"]]
        tally[0] += 1
        if rec["ts"] > cutoff:
            tally[3] += 1
            continue
        try:
            assert reader is not None
            result = reader(rec["target"], rec["ts"])
        except Exception as exc:  # noqa: BLE001 - default comparisons keep the arm unjudged
            if report_source_failures:
                return {**out, "unmeasured": f"outcome unreadable: {exc}"}
            result = None
        if result is not None:
            tally[1] += 1
            tally[2] += int(result)
            ordered[rec["arm"]].append(bool(result))
    for side, (assigned, judged, ok, maturing) in arms.items():
        out[side] = {
            "assigned": assigned,
            "judged": judged,
            "success": ok,
            "maturing": maturing,
            "rate": (ok / judged) if judged else None,
        }
    out["results"] = ordered
    inv, hold = out["invoke"], out["hold"]
    if inv["rate"] is not None and hold["rate"] is not None:
        se = math.sqrt(
            inv["rate"] * (1 - inv["rate"]) / inv["judged"]
            + hold["rate"] * (1 - hold["rate"]) / hold["judged"]
        )
        out["uplift"] = inv["rate"] - hold["rate"]
        out["needed"] = max(MIN_UPLIFT, 2 * se)
    out["per_arm_for_min_uplift"] = per_arm_needed(hold["rate"])
    return out


def per_arm_needed(base_rate: float | None) -> int | None:
    """Judged targets per arm at which 2 standard errors of the difference shrink to MIN_UPLIFT,
    at this base rate. Printed beside `short: k of MIN_PER_ARM`, because MIN_PER_ARM alone hid that a
    30-per-arm trial at a 65% base rate can show only a ~25-point uplift (2026-12-02). None when the
    hold arm has no judged target yet."""
    if base_rate is None:
        return None
    p = min(max(base_rate, 0.05), 0.95)  # a 0% or 100% early read is not a variance estimate
    return math.ceil(2 * p * (1 - p) * (2 / MIN_UPLIFT) ** 2)


def decide(cmp: dict, status: str) -> str:
    """One of: keep, short, retire, reactivate, unmeasured."""
    if "unmeasured" in cmp:
        return "unmeasured"
    if status == "vetoed":
        return "keep"
    inv, hold = cmp["invoke"]["judged"], cmp["hold"]["judged"]
    if min(inv, hold) < MIN_PER_ARM:
        return "short"
    uplift, needed = cmp.get("uplift", 0.0), cmp.get("needed", MIN_UPLIFT)
    if status == "retired":
        return "reactivate" if uplift >= needed else "keep"
    return "retire" if uplift <= 0 else "keep"


def bound_hooks() -> dict[str, list[str]]:
    import capability_advisor

    hooks = {}
    for surface, bindings in capability_advisor.SURFACE_BINDINGS.items():
        lane = surface.split(":", 1)[0]
        if ":" in surface and lane in OUTCOME_READERS and isinstance(bindings, dict):
            hooks[surface] = sorted(k for k in bindings if k != capability_advisor.NO_BINDING)
    return hooks


# The capabilities whose own situation IS a lane decision (full-test register, 2026-12-06,
# Audits/Orchestrator/2026-12-06-capability-full-tests.md). Every other live capability is tested in
# its own situation instead. `coverage` reports how many of these have a live comparison.
LANE_FIT = (
    "runtime-ac-checks",
    "deliberate-break-verifier",
    "repo-playbook",
    "testgen-lane",
    "codemod-campaign",
    "cross-repo-coordination",
    "docs-drift-fix-agent",
    "adversarial-review",
    "frontend-verifier",
    "role-adjudicator",
    "partitioned-review",
    "stall-watcher",
    "redirect-policy",
    "redirect-plan",
    "live-keepalive-supervisor",
    "role-triage",
    "thompson-hybrid-routing",
)


# Lane-fit capabilities whose comparison lives in their OWN situation, not at a lane hook
# (2026-12-09, owner direction: every capability under a live comparison where it fits). DATA, not
# prose: capability -> the reader of its own comparison. Each reader returns `source`, `counts`
# (every value a count, None when its source is unread) and `stops_at`: "" once the comparison holds
# the observations its rule needs, else the SPECIFIC missing step, so a zero never reads as no
# demand.
#   thompson-hybrid-routing  router exploration draws per arm (exploration_review's reader and its
#                            window); hooked when BOTH arms have >= 1 draw.
#   docs-drift-fix-agent     Maint 87's repair-issue chain across the fleet
#                            (value_chain_monitor.docs_drift_fleet, the monitor's window); hooked
#                            at >= 1 filed issue.
#   adversarial-review       its post-merge verdicts against later ground truth (its value-chain
#                            row, value_chain_monitor.chain_row); hooked at >= 1 verdict whose
#                            target reached a judged (terminal) outcome. 8 invocations in 30 days
#                            would need ~19 months for 30 per arm at 80/20, so it gets no arm.
#   codemod-campaign         the paired trial's arms over a detected fleet campaign
#                            (campaign_trial.value_chain_counts, the monitor's window); hooked
#                            once a campaign has members in both arms and was dispatched. Its
#                            opener:start preparer stays, but fired on 0 of 227 starts.
OWN_SITUATION_ARMS = ("epsilon-greedy", "thompson-hybrid")


def _thompson_situation() -> dict:
    import exploration_review
    import value_chain_monitor as vcm

    # exploration_review's own window, so this row and the routing-mode gate count one population.
    window = exploration_review.RECORDED_EVIDENCE_WINDOW_DAYS
    source = f"router exploration draws, {window}d"
    evidence = vcm.exploration_evidence(window)
    if "evidence_error" in evidence:
        return {
            "source": source,
            "counts": dict.fromkeys(OWN_SITUATION_ARMS),
            "stops_at": "unmeasured",
        }
    by_mode = {row["mode"]: row for row in evidence["mode_counts"]}
    counts: dict[str, int | None] = {}
    for arm in OWN_SITUATION_ARMS:
        counts[arm] = int((by_mode.get(arm) or {}).get("runs", 0))
    for arm in OWN_SITUATION_ARMS:
        counts[f"{arm} judged"] = int((by_mode.get(arm) or {}).get("outcome_runs", 0))
    missing = [arm for arm in OWN_SITUATION_ARMS if counts[arm] == 0]
    return {
        "source": source,
        "counts": counts,
        "stops_at": ("no_draw:" + ",".join(missing)) if missing else "",
    }


DOCS_DRIFT_LABELS = {
    "runs": "Maint 87 runs",
    "filed": "issues filed",
    "acted_on": "with a PR",
    "outcome": "PR merged",
    "outcome_success": "closed by merged PR",
}


def _docs_drift_situation(gh_fn: Callable | None = None, now: int | None = None) -> dict:
    import value_chain_monitor as vcm

    if gh_fn is None:
        import switch_review

        gh_fn = switch_review._gh_call
    now = int(time.time()) if now is None else now
    repos = [f"stranske/{name}" for name in FLEET_REPOS]
    source = f"fleet Maint 87 repair chain, {vcm.WINDOW_DAYS}d"
    chain = vcm.docs_drift_fleet(gh_fn, now - vcm.WINDOW_DAYS * 86400, now, repos)
    if chain is None:
        return {
            "source": source,
            "counts": dict.fromkeys(DOCS_DRIFT_LABELS.values()),
            "stops_at": "unmeasured",
        }
    counts = {label: chain[field] for field, label in DOCS_DRIFT_LABELS.items()}
    if chain["runs"] == 0:
        stops = "no_run"
    elif chain["filed"] == 0:
        stops = "no_issue_filed"
    else:
        stops = ""
    return {"source": source, "counts": counts, "stops_at": stops}


ADVERSARIAL_LABELS = {
    "invocation_count": "verdicts",
    "acted_on": "acted on",
    "outcome": "judged outcome",
    "outcome_success": "durable",
}


def _adversarial_situation(row_fn: Callable[[str], dict | None] | None = None) -> dict:
    import value_chain_monitor as vcm

    row = (row_fn or vcm.chain_row)("adversarial-review")
    source = f"post-merge verdicts vs later ground truth, {vcm.WINDOW_DAYS}d"
    if row is None:
        return {
            "source": source,
            "counts": dict.fromkeys(ADVERSARIAL_LABELS.values()),
            "stops_at": "unmeasured",
        }
    counts = {label: row.get(field) for field, label in ADVERSARIAL_LABELS.items()}
    if any(value is None for value in counts.values()):
        stops = "unmeasured"
    elif counts["verdicts"] == 0:
        stops = "not_invoked"
    elif counts["judged outcome"] == 0:
        stops = "no_judged_outcome"
    else:
        stops = ""
    return {"source": source, "counts": counts, "stops_at": stops}


CODEMOD_CAMPAIGN_LABELS = {
    "screen_runs": "screen runs",
    "detected": "campaigns detected",
    "range": "range members",
    "usual": "usual members",
    "dispatched": "campaigns dispatched",
}


def _codemod_campaign_situation(db: Path | None = None, now: int | None = None) -> dict:
    """codemod-campaign's own situation is a FLEET CAMPAIGN, and its comparison is the paired trial
    (owner decision 2026-12-09, campaign_trial.py): range half vs usual half of the same campaign.
    Hooked once a campaign has members in both arms and its range half was dispatched; an uncalled
    detector (0 screen runs) stops at `no_screen`, never `no_campaign`."""
    import campaign_trial
    import feedback
    import value_chain_monitor as vcm

    now = int(time.time()) if now is None else now
    source = f"campaign_trial paired arms, {vcm.WINDOW_DAYS}d"
    got = campaign_trial.value_chain_counts(
        feedback.DB_PATH if db is None else db, now=now, window_s=vcm.WINDOW_DAYS * 86400
    )
    if got is None:
        return {
            "source": source,
            "counts": dict.fromkeys(CODEMOD_CAMPAIGN_LABELS.values()),
            "stops_at": "unmeasured",
        }
    counts = {label: got[field] for field, label in CODEMOD_CAMPAIGN_LABELS.items()}
    if got["screen_runs"] == 0 and got["detected"] == 0:
        stops = "no_screen"
    elif got["detected"] == 0:
        stops = "no_campaign"
    elif got["range"] == 0 or got["usual"] == 0:
        stops = "one_arm_empty"
    elif got["dispatched"] == 0:
        stops = "not_dispatched"
    else:
        stops = ""
    return {"source": source, "counts": counts, "stops_at": stops}


PRC1_LABELS = {
    "qualifying_seen": "qualifying corpora",
    "counted": "counted",
    "discordant": "discordant items",
    "uplift": "review-only defects",
    "fabricated": "fabricated citations",
}


def _partitioned_review_situation(status_fn: Callable[[], dict] | None = None) -> dict:
    """partitioned-review's own situation since 2026-12-12 is a CORPUS review (repo-audit phase 3, the
    research program's D4 verifications until they were unbound on 2026-12-19), and its comparison is
    the current trial (TRIAL_ID: PRC-5 since 2026-12-19, repo-audit phase-3 lists of >= 20 candidates,
    the review as a second reader whose review-only findings are judged REAL or not) against the lead's
    sealed disposition (partitioned_review.trial_status, the pass number). Hooked once one corpus is
    counted; none seen yet stops at `no_corpus_yet`, never at "no demand"."""
    import partitioned_review

    source = f"{partitioned_review.TRIAL_ID} corpus trials (partitioned_review.trial_status)"
    try:
        status = (status_fn or partitioned_review.trial_status)()
    except Exception:  # noqa: BLE001 - an unreadable record is unmeasured, never a zero
        return {
            "source": source,
            "counts": dict.fromkeys(PRC1_LABELS.values()),
            "stops_at": "unmeasured",
        }
    counts = {label: status.get(field) for field, label in PRC1_LABELS.items()}
    if not status.get("qualifying_seen"):
        stops = "no_corpus_yet"
    elif not status.get("counted"):
        stops = "none_counted"
    else:
        stops = ""
    return {"source": source, "counts": counts, "stops_at": stops}


OWN_SITUATION: dict[str, Callable[[], dict]] = {
    "partitioned-review": _partitioned_review_situation,
    "thompson-hybrid-routing": _thompson_situation,
    "docs-drift-fix-agent": _docs_drift_situation,
    "adversarial-review": _adversarial_situation,
    "codemod-campaign": _codemod_campaign_situation,
}


def coverage(
    *,
    ledger: dict | None = None,
    hooks: dict[str, list[str]] | None = None,
    own: dict[str, Callable[[], dict]] | None = None,
    now: float | None = None,
) -> dict:
    """How many lane-fit capabilities are under a live comparison, and where each one stops.

    Three steps, each needed by the next: BOUND (a lane surface offers it), INVOKER (a preparer
    builds what invoking it adds), ASSIGNED (at least one target drew an arm). `hooked` counts the
    last step; the pass number is `hooked: K of N`. A capability's `stops_at` names its first
    missing step, so a zero reads as a wiring gap and never as "no demand".

    A capability in OWN_SITUATION (`own`) is measured in its own situation instead
    (`situation: own`): its reader's counts and `stops_at`. It counts as hooked once its rule is
    met, and as wired whenever its comparison is readable; a reader that raises is `unmeasured`,
    never a zero."""
    hooks = bound_hooks() if hooks is None else hooks
    own = OWN_SITUATION if own is None else own
    caps = ledger if ledger is not None else capabilities.load_declared(capabilities.REG)
    rows = []
    for cid in LANE_FIT:
        at = sorted(h for h, bound in hooks.items() if cid in bound)
        if cid in own:
            try:
                got = own[cid]()
            except Exception as exc:  # noqa: BLE001 - an unreadable comparison is unmeasured
                got = {
                    "source": f"reader failed ({type(exc).__name__})",
                    "counts": {},
                    "stops_at": "unmeasured",
                }
            rows.append(
                {"capability": cid, "hooks": at, "invoke": 0, "hold": 0, "situation": "own", **got}
            )
            continue
        invoke = hold = 0
        for hook in at:
            for rec in arm_records(hook, cid, ledger=caps):
                invoke += rec["arm"] == "invoke"
                hold += rec["arm"] == "hold"
        invoke_judged = hold_judged = None
        if not at:
            stops = "unbound"
        elif cid not in PREPARERS:
            stops = "no_invoker"
        elif invoke + hold == 0:
            stops = "no_arm_yet"
        else:
            stops = ""
            for hook in at:
                if hook not in HOOK_OUTCOME_READERS:
                    continue
                cmp = compare(hook, cid, ledger=caps, now=now)
                if "unmeasured" in cmp:
                    stops = "unmeasured"
                    invoke_judged = hold_judged = None
                    break
                invoke_judged = cmp["invoke"]["judged"]
                hold_judged = cmp["hold"]["judged"]
        row = {"capability": cid, "hooks": at, "invoke": invoke, "hold": hold, "stops_at": stops}
        if invoke_judged is not None:
            row["invoke_judged"] = invoke_judged
            row["hold_judged"] = hold_judged
        rows.append(row)
    hooked = sum(1 for r in rows if not r["stops_at"])
    wired = sum(
        1
        for r in rows
        if r["stops_at"] in ("", "no_arm_yet")
        or (r.get("situation") == "own" and r["stops_at"] != "unmeasured")
    )
    own_rows = sum(1 for r in rows if r.get("situation") == "own")
    return {
        "total": len(rows),
        "hooked": hooked,
        "wired": wired,
        "own_situation": own_rows,
        "rows": rows,
    }


def format_coverage(out: dict) -> list[str]:
    lines = [
        f"hooked: {out['hooked']} of {out['total']} lane-fit capabilities have an arm assigned or "
        f"an own-situation comparison with observations (wired, bound + invoker or own reader: "
        f"{out['wired']} of {out['total']}; own situation: {out.get('own_situation', 0)})"
    ]
    for r in out["rows"]:
        if r.get("situation") == "own":
            counts = ", ".join(
                f"{k} {'unmeasured' if v is None else v}" for k, v in r["counts"].items()
            )
            state = f"stops at {r['stops_at']}" if r["stops_at"] else "hooked"
            lines.append(
                f"  {r['capability']}: own_situation; {r['source']}: {counts or '-'}; {state}"
            )
            continue
        where = ", ".join(r["hooks"]) or "-"
        state = r["stops_at"] or "hooked"
        judged = ""
        if r.get("invoke_judged") is not None and r.get("hold_judged") is not None:
            judged = f"; invoke judged {r['invoke_judged']} / hold judged {r['hold_judged']}"
        lines.append(
            f"  {r['capability']}: {state}; hooks {where}; "
            f"arms invoke {r['invoke']} / hold {r['hold']}{judged}"
        )
    return lines


def review(
    *,
    now: int | None = None,
    hooks: dict[str, list[str]] | None = None,
    state: dict | None = None,
    path: Path | None = None,
    compare_fn: Callable[[str, str], dict] | None = None,
    bar_fn: Callable[[str, str, dict, str, dict], dict] | None = None,
    write: bool = True,
) -> dict:
    """Apply due proposals and demotions, file new proposals; FYI lines for the weekly review.

    Each line also carries the pair's verdict bar and whether its measured arrivals can reach it
    (`bar_reading`), and a last line prints the pass number (`format_reach_summary`). A caller that
    stubs `compare_fn` gets bar readings only from its own `bar_fn`, never from live files."""
    if write and state is None:
        with _state_lock(path):
            return review(
                now=now,
                hooks=hooks,
                state=load_state(path),
                path=path,
                compare_fn=compare_fn,
                bar_fn=bar_fn,
                write=True,
            )
    now = int(time.time()) if now is None else now
    state = load_state(path) if state is None else state
    hooks = bound_hooks() if hooks is None else hooks
    if bar_fn is None and compare_fn is None:
        ledger: dict | None = None

        def bar_fn(h: str, c: str, cmp: dict, status: str, entry: dict) -> dict:
            nonlocal ledger
            if ledger is None:
                ledger = capabilities.load_declared(capabilities.REG)
            return bar_reading(h, c, cmp, status=status, now=now, entry=entry, ledger=ledger)

    # The default comparator judges on the review's own clock, so an explicit `now` moves both.
    compare_fn = compare_fn or (lambda h, c: compare(h, c, now=now))
    lines, rows, readings = [], [], []
    if not hooks:
        lines.append("lane hooks: none bound (no `<lane>:<decision>` surface binds a capability)")
    for hook, caps in sorted(hooks.items()):
        for cid in caps:
            entry = state.setdefault(hook, {}).setdefault(cid, {"status": "active"})
            entry["status"] = status_of(state, hook, cid)
            cmp = compare_fn(hook, cid)
            verdict = decide(cmp, entry["status"])
            proposed = entry.get("retire_proposed_at")
            if entry["status"] == "active" and entry.get("retire_vetoed_at") is not None:
                entry.pop("retire_proposed_at", None)
                if verdict == "retire":
                    verdict = "keep"
            elif proposed is not None and entry["status"] == "active":
                # A retirement applies only if the comparison STILL shows no uplift when it comes
                # due; an uplift that recovered withdraws it.
                if verdict != "retire":
                    entry.pop("retire_proposed_at", None)
                    entry["withdrawn_at"] = now
                    verdict = "withdrawn"
                elif now - proposed >= PROPOSAL_DAYS * 86400:
                    entry.update(status="retired", retired_at=now)
                    entry.pop("retire_proposed_at", None)
                    verdict = "retired"
            elif verdict == "retire":
                entry["retire_proposed_at"] = now
            elif verdict == "reactivate":
                entry.update(status="active", reactivated_at=now)
            rows.append(
                {
                    "hook": hook,
                    "capability": cid,
                    "status": entry["status"],
                    "decision": verdict,
                    "compare": cmp,
                }
            )
            lines.append(_line(hook, cid, entry, verdict, cmp, now))
            if bar_fn is not None:
                # After _line: an owner bar's freeze is written by preregistered_readout first.
                reading = bar_fn(hook, cid, cmp, entry["status"], entry)
                readings.append(reading)
                rows[-1]["bar"] = {k: v for k, v in reading.items() if k != "bar"}
                lines[-1] += format_bar(reading)
    if readings:
        lines.append(format_reach_summary(readings))
    if write:
        save_state(state, path)
    return {"rows": rows, "lines": lines, "state": state}


def _line(hook: str, cid: str, entry: dict, verdict: str, cmp: dict, now: int) -> str:
    if verdict == "unmeasured":
        return (
            f"lane hook {hook} {cid}: {entry['status']}; outcome unmeasured ({cmp['unmeasured']})"
            + (ARRIVAL_LINES[(hook, cid)]() if (hook, cid) in ARRIVAL_LINES else "")
        )
    i, h = cmp["invoke"], cmp["hold"]
    arms = (
        f"invoke {i['success']}/{i['judged']} judged ({i.get('assigned', i['judged'])} assigned, "
        f"{i.get('maturing', 0)} maturing), "
        f"hold {h['success']}/{h['judged']} judged ({h.get('assigned', h['judged'])} assigned, "
        f"{h.get('maturing', 0)} maturing)"
    )
    need = cmp.get("per_arm_for_min_uplift")
    power = (
        f"; a {round(MIN_UPLIFT * 100)}-point uplift needs ~{need} judged per arm at this base rate"
        if need
        else ""
    )
    tail = {
        "short": f"short: {min(i['judged'], h['judged'])} of {MIN_PER_ARM} per arm",
        "retire": "no uplift: proposed for retirement"
        + (
            f", applies in {max(0, PROPOSAL_DAYS - (now - entry['retire_proposed_at']) // 86400)} d "
            f"unless retirement is vetoed (`lane_hooks.py veto-retirement {hook} {cid}`) "
            "or the uplift recovers"
            if entry.get("retire_proposed_at") is not None
            else ""
        ),
        "retired": f"retired after {PROPOSAL_DAYS} d with no uplift and no retirement veto "
        f"(still invoked on {round(ACTIVE_HOLDBACK * 100)}% so it can come back)",
        "reactivate": "reactivated: the uplift returned",
        "withdrawn": "retirement withdrawn: the uplift recovered",
        "keep": (
            "retirement vetoed: staying active"
            if entry.get("retire_vetoed_at") is not None
            else "no change"
        ),
    }[verdict]
    return (
        f"lane hook {hook} {cid}: {entry['status']}; {arms}; {tail}{power}"
        + preregistered_readout(hook, cid, cmp, now, entry=entry)
        + (ARRIVAL_LINES[(hook, cid)]() if (hook, cid) in ARRIVAL_LINES else "")
    )


# Pre-registered bars read on the review line itself, so the pass number is what the named query
# prints (value-chain gate). Owner rule 2026-12-12: a read is CRITERION-triggered (N judged per arm,
# sized for power >= 0.8 under a significance-test bar, never "observed >= effect", which caps power
# near 0.5); a date is only a stop rule that prints "condition never arrived: K of N".
# deliberate-break-verifier at closer:repair, registered 2026-12-12 before any result
# (CHECKPOINT-restart-dbv.md; Audits/Orchestrator/2026-12-10-pending-readings.md): one-sided exact
# Fisher p < .05 at 42 judged per arm = power 0.83 for +30 points at a 0.3 hold rate (0.80 at 36 for a
# 0.2 hold rate); false pass at no effect 0.03.
PREREGISTERED: dict[tuple[str, str], dict[str, Any]] = {
    DBV_RESTART: {
        "alpha": 0.05,
        "per_arm": 42,
        "effect": 0.30,
        # Moved from 2027-04-30 by owner decision 2026-12-20, before any result was read (3 and 1
        # judged): at 3.7 a week, 42 per arm projects to 2027-06-01.
        "stop": "2027-06-30",
        "lag_days": 7,  # the same issue's next merge-time verdict: no fixed window; a week assumed
    },
    # runtime-ac-checks at closer:pre-merge, registered 2026-12-12 before any result
    # (CHECKPOINT-restart-rac.md): one-sided exact Fisher p < .05 at 56 judged per arm = power >= 0.8
    # for +25 points at any delivery rate from 0.1 to 0.5 in the hold arm (56 is the worst case, at
    # 0.3-0.4); false pass at no effect 0.03. Success: the issue DELIVERED (premerge_outcome). The
    # stop date only ends the wait: past it the line prints "condition never arrived: K of 56".
    RAC_PRE_MERGE: {
        "alpha": 0.05,
        "per_arm": 56,
        "effect": 0.25,
        "stop": "2027-01-31",
        "lag_days": 14,  # PREMERGE_REOPEN_WINDOW_S
    },
}


def _premerge_arrivals() -> str:
    """The arrival reading the pre-merge arm waits on, beside its counts (owner redirect 2026-12-12)."""
    try:
        import runtime_ac_gate

        return "; arrivals: " + runtime_ac_gate.format_premerge_report(
            runtime_ac_gate.premerge_report()
        )
    except Exception as exc:  # noqa: BLE001 - an unreadable arrival line is named, never silent
        return f"; arrivals: unreadable ({type(exc).__name__})"


# A hook whose review line also carries what the arm waits on (FYI; never consulted by a verdict).
ARRIVAL_LINES: dict[tuple[str, str], Callable[[], str]] = {RAC_PRE_MERGE: _premerge_arrivals}


def fisher_one_sided(a: int, n1: int, c: int, n2: int) -> float:
    """P(invoke successes >= a) under no difference: one-sided exact (hypergeometric) test."""
    total, k = n1 + n2, a + c
    if not total or not n1 or not n2:
        return 1.0
    return sum(
        math.comb(n1, x) * math.comb(n2, k - x) / math.comb(total, k)
        for x in range(a, min(k, n1) + 1)
        if 0 <= k - x <= n2
    )


def preregistered_readout(
    hook: str, cid: str, cmp: dict, now: float | None = None, *, entry: dict | None = None
) -> str:
    """The pre-registered bar's reading. The FIRST decision it reaches is frozen in `entry` (the
    hook's review state): the Fisher test on the first `per_arm` judged targets of each arm in
    assignment order, or, once the stop date passes short of them, "condition never arrived". Later
    observations never change a frozen verdict and never revive a trial that stopped short."""
    bar = PREREGISTERED.get((hook, cid))
    if not bar or "invoke" not in cmp:
        return ""
    i, h = cmp["invoke"], cmp["hold"]
    n = bar["per_arm"]
    head = (
        f"; pre-registered bar: one-sided exact p < {bar['alpha']} at {n} judged per arm "
        f"(power 0.8 for +{round(bar['effect'] * 100)} pts), stop {bar['stop']}: "
    )
    frozen = (entry or {}).get("preregistered")
    if not isinstance(frozen, dict):
        frozen = None
        stop = datetime.strptime(bar["stop"], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
        if min(i["judged"], h["judged"]) < n:
            if (time.time() if now is None else now) <= stop:
                return head + f"short ({i['judged']} and {h['judged']} of {n} judged)"
            frozen = {"verdict": "never_arrived", "judged": min(i["judged"], h["judged"])}
        else:
            # Both arms have N: the read is the criterion, not the date. The first N judged per arm
            # in assignment order are the same N whenever this runs, so a first read after the stop
            # gives the verdict the criterion would have given, never "never arrived".

            def first(side: str) -> tuple[int, int]:
                got = (cmp.get("results") or {}).get(side)
                if isinstance(got, list) and len(got) >= n:
                    return sum(1 for r in got[:n] if r), n
                return cmp[side]["success"], cmp[side]["judged"]

            (a, n1), (c, n2) = first("invoke"), first("hold")
            p = fisher_one_sided(a, n1, c, n2)
            frozen = {
                "verdict": "PASS" if p < bar["alpha"] else "NOT MET",
                "invoke": [a, n1],
                "hold": [c, n2],
                "uplift": a / n1 - c / n2,
                "p": p,
            }
        frozen["decided_at"] = int(time.time() if now is None else now)
        if entry is not None:
            entry["preregistered"] = frozen
    if frozen["verdict"] == "never_arrived":
        if frozen.get("judged") is None:
            return head + "condition never arrived: no decision was read before the stop"
        return head + f"condition never arrived: {frozen['judged']} of {n}"
    return (
        head
        + f"uplift {frozen['uplift'] * 100:+.0f} pts, p {frozen['p']:.3f} "
        + f"(frozen at {frozen['invoke'][1]} and {frozen['hold'][1]} judged): "
        + frozen["verdict"]
    )


# ---- The verdict measure: clean delivery, a bar per pair, and whether its arrivals can reach it -----
#
# WHY (2026-12-20). On 2026-12-20 `review --dry-run` printed 20 hooked pairs and no verdict in sight for
# any of them. The comparison read the lane's binary "issue met", which succeeds about 84% of the time
# anyway (380 judged in 30 days), with a 20% hold arm: a +10-point uplift needed 38-178 judged per arm,
# a ceiling of +16 points made larger effects impossible to show, and only 30-60% of assignments were
# ever judged (an issue the closer never records stays unjudged). Hold arms held 0-27 judged after 2-3
# weeks, and the two pre-registered bars could not reach their n by their stop dates. Activity
# accumulated with no decision, so "improve or retire on evidence" could not happen.
#
# THE MEASURE (pre-registered 2026-12-20, before any arm-split result under it; base rates below are
# pooled over both arms). CLEAN DELIVERY within CLEAN_WINDOW_S of the decision, read for BOTH arms from
# records the lanes already write (no new store):
#   True  -> the hook's own success disposition (CLEAN_SUCCESS; default `met`, an evidence-only follow-up
#            counting as met as in closer_outcome) was recorded inside the window, the closer dispatched
#            no repair beyond the decision's own (CLEAN_OWN_DISPATCHES; closer rounds journal,
#            `repair-dispatch`), no not-met disposition followed it inside the window, and the merged
#            PR is not labelled `broke_later`/`reverted` by durability_sweep (`_merge_durability`, which
#            drops feedback.LEARNING_EXCLUDED_FAILURE_CLASSES rows: an unjudgeable or transient row is
#            unknown, never a failure);
#   False  -> a not-success disposition came first, an extra repair was needed, the issue was redone
#            after its success, the merge broke later, or nothing was delivered inside the window;
#   None   -> the read is not due (every assignment is read once, CLEAN_READ_S after it, so the first N
#            judged in assignment order are the same N at every read), or `obsolete` came first.
# An ORPHAN PR (the target is the PR itself; the closer's rounds journal names it with `pr` equal to the
# target's number) has no closure row: outcomes.jsonl records issue closures only. Its success is its own
# merge inside the window (`_orphan_merges`), under the same rework and durability rules (#1931: before
# this, 40 of 81 window-closed redirect-plan assignments were orphan PRs, every one scored False).
# CLEAN_READ_S: durability_sweep labels a merge only GRACE_DAYS after it (0 of 235 live broke_later or
# reverted labels landed within 7 days), so a read when the window closes could never see one, and the
# cached True was final. The read waits for a merge on the window's last day to be labelled, plus a day
# for the hourly sweep's backoff; test_the_read_waits_for_the_durability_label_... pins the relation.
# Measured 2026-12-20 on window-closed assignments, both arms pooled: closer:repair 46 of 121 clean
# (0.38), closer:stall 59 of 211 (0.28), opener:start 36 of 82 (0.44); 98% of window-closed assignments
# judged. Re-measured the same day with orphan PRs read by their own merge (#1931): closer:repair 52 of
# 121 (0.43), closer:stall 92 of 211 (0.44), opener:start 82 of 182 (0.45), all inside base_range. Variance p(1-p) 0.20-0.24 against 0.13 at the 0.84 met rate, but the outcome is far from its
# ceiling, so a +25-point effect exists to be shown, and almost every assignment is scored.
#
# THE BAR (CLEAN_BAR): one-sided exact Fisher p < 0.05 at 140 invoke and 35 hold judged, the 80/20 split
# the active default draws. Exact power >= 0.80 for +25 points at EVERY hold rate from 0.10 to 0.65 (the
# worst case, 0.801, at 35/140), false pass at no effect <= 0.035. Counted from CLEAN_FROM (assignments
# before it were already read by arm, so they are not pre-registered evidence). Stop CLEAN_STOP, one
# 90-day evidence window: a date only ends the wait, and past it a bar short of its n prints
# "condition never arrived: K of N". The owner's two earlier bars (PREREGISTERED) keep their own measure
# and n; their reachability is read the same way.
#
# REACHABILITY (the pass number). Each review projects when each arm reaches its n from the pair's
# measured arrival rate (first assignment per target over ARRIVAL_WINDOW_S, both arms) times that arm's
# share, adds the outcome lag, and compares with the stop date. A pair that cannot reach its bar needs a
# better situation, not more waiting, and the summary line names it.
#
# Latched-gate check. (1) What drains a short bar: arrivals at the decision point, which the lanes make
# while the bar waits; nothing here gates an arm. (2) Yes: the bar is read-only and never closes a hook.
# (3) One window: the reader judges the same assignments the arrival rate counts (arm_records of this
# hook). (4) Drained: "decided" (PASS / NOT MET, frozen) counts as reached; the summary prints
# "K of N" and "cannot reach: none" when nothing is short, and an unreadable source prints `unmeasured`
# with the pair named, never a zero.
CLEAN_WINDOW_S = 7 * 86400
CLEAN_READ_S = CLEAN_WINDOW_S + (7 + 1) * 86400  # + durability_sweep.GRACE_DAYS + one day
CLEAN_FROM = 1797811200  # 2026-12-21T00:00Z
CLEAN_STOP = "2027-03-21"
CLEAN_BAR: dict[str, Any] = {
    "alpha": 0.05,
    "effect": 0.25,
    "invoke_n": 140,
    "hold_n": 35,
    "base_range": (0.10, 0.65),
    "from": CLEAN_FROM,
    "stop": CLEAN_STOP,
    "lag_days": CLEAN_READ_S / 86400,
}
# The same bar sized for a 50/50 split (EVEN_SPLIT): exact power 0.811 for +25 points at the worst hold
# rate from 0.10 to 0.65, false pass <= 0.036, at 56 judged per arm (the runtime-ac pre-merge precedent).
CLEAN_BAR_EVEN: dict[str, Any] = {**CLEAN_BAR, "invoke_n": 56, "hold_n": 56}
# A pair whose stop is not CLEAN_STOP (owner decision 2026-12-21). Both pairs reach their n at five or
# more arrivals a week by this date and miss CLEAN_STOP at their measured rate (role-triage ~8-9 a
# week, projected 2027-03-28; the keepalive supervisor 3 a week after the burst). The n, the measure
# and CLEAN_FROM are unchanged, and a verdict still freezes at the first n judged per arm, whenever
# that is: a later stop only ends a longer wait.
PAIR_STOP: dict[tuple[str, str], str] = {
    ROLE_TRIAGE_START: "2027-06-30",
    **{pair: "2027-06-30" for pair in STOP_NOTES},
}
# ---- Per-case bars (owner decision 2026-12-21) -----------------------------------------------------
# WHY. Six pairs could not reach a randomised bar before their stop at their measured arrivals.
# frontend-verifier sees about one UI target a week across its three hooks (35 UI merges in 90 days,
# 0 of 178 fleet merges from 12-13 to 12-20), and epic-decomposition about one epic-sized start a
# month (1 epic-sized issue filed since 2026-11-18). A hold arm at those rates is pure loss: it
# withholds the capability from the few cases it exists for and still cannot decide. Each case is
# read on its own instead, on a measure that needs no comparison to show the capability did its job.
# epic-decomposition was NOT bound at closer:pr-final: of its 14 non-bot not-met targets (30 d to
# 2026-12-20), 0 failed on size or scope (side-session note closer-revive-prfinal-hooks-2026-12-20).
#
#   frontend-verifier (pooled over FRONTEND_HOOKS: one intervention, one read). A CASE is an invoked
#     UI target; it is CAUGHT when, within CLEAN_WINDOW_S of its first assignment, frontend_verify.py
#     recorded a failing run on the target's own branch and then a passing run at a later head (a UI
#     defect found and fixed before delivery; trip-planner#2146 on 12-13 was one). A case with no
#     run, only passing runs, or a failure never fixed is judged not caught. PASS: >= 2 caught among
#     the first 6 judged cases. A judgment call, stated as one: it asks whether the verify finds
#     defects often enough to pay for itself, not for an uplift.
#   epic-decomposition (opener:start; retired and unbound 2026-12-23, so nothing reads this entry until
#     it is bound again). A CASE is an invoked epic-sized start, read on clean delivery
#     (clean_outcome, the same measure as every clean bar). PASS: >= 2 clean of the first 3 judged.
#     Three cases can show whether the plan block lets an epic land; they cannot show an uplift.
#
# Both count from CLEAN_FROM and stop 2027-06-30. A first read after the stop still decides from the
# cases before it; short of n past stop + lag prints "condition never arrived", and for these two
# that is a measured-demand record, the evidence a retirement decision would cite.
#
# Latched-gate check. (1) Cases drain the bar: arrivals at the hook, which the lanes make while it
# waits. (2) Yes: the bar is read-only and never closes a hook; with no hold arm every eligible
# target is invoked. (3) One population: the cases read are the arm records the arrival rate counts.
# (4) Drained: PASS or NOT MET, frozen in the hook's review state; "caught 0 of 6" is a NOT MET that
# prints its zero, and an unreadable run record or ledger prints `unmeasured`, never a zero.
PER_CASE_STOP = "2027-06-30"
PER_CASE_BAR: dict[tuple[str, str], dict[str, Any]] = {
    **{
        pair: {
            "group": FRONTEND_HOOKS,
            "n": 6,
            "k": 2,
            "reader": "frontend_catch",
            "success": "caught",
            "cases": "invoked UI targets",
            "measure": (
                "a frontend_verify.py run that failed, then passed at a later head on the target's "
                f"own branch within {round(CLEAN_WINDOW_S / 86400)} d"
            ),
            "lag_days": CLEAN_WINDOW_S / 86400,
        }
        for pair in FRONTEND_HOOKS
    },
    EPIC_START: {
        "group": (EPIC_START,),
        "n": 3,
        "k": 2,
        "reader": "clean",
        "success": "clean",
        "cases": "invoked epic-sized starts",
        "measure": f"clean delivery within {round(CLEAN_WINDOW_S / 86400)} d",
        "lag_days": CLEAN_READ_S / 86400,
    },
}
# Pairs whose verdict is read in ANOTHER comparison (owner decision 2026-12-20): their arrivals here
# cannot reach a bar, and the review names where the verdict comes from instead of "cannot reach". The
# hook stays active; only its bar is not read here. DATA: pair -> where.
VERDICT_ELSEWHERE: dict[tuple[str, str], str] = {
    ("closer:salvage", "deliberate-break-verifier"): "its closer:repair bar (same intervention)",
    ("closer:salvage", "runtime-ac-checks"): "its closer:repair bar (same intervention)",
    ("opener:start", "codemod-campaign"): "its paired campaign trial (OWN_SITUATION)",
    ("closer:repair", "testgen-lane"): "its own situation, local testgen runs (value-chain row)",
    ("opener:start", "testgen-lane"): "its own situation, local testgen runs (value-chain row)",
}
# The decision itself dispatches one repair at these hooks (closer:repair repairs; closer:stall and
# closer:salvage continue or reduce the branch through a repair dispatch), so only a further one is rework.
CLEAN_OWN_DISPATCHES: dict[str, int] = {"closer:repair": 1, "closer:salvage": 1, "closer:stall": 1}
CLEAN_SUCCESS: dict[str, frozenset[str]] = {
    "closer:salvage": SALVAGE_MERGED,
    "closer:stall": STALL_MERGED,
}
ARRIVAL_WINDOW_S = 14 * 86400
_REPAIR_INDEX: dict[tuple, dict[str, list[float]]] = {}
_ORPHAN_INDEX: dict[tuple, dict[str, list[float]]] = {}


def _repair_dispatches(path: Path | None = None) -> dict[str, list[float]]:
    """target -> round end times of every `repair-dispatch` in the closer's rounds journal (cached by
    the file's size and mtime: the journal is ~50 MB and every pair reads it)."""
    log = Path(path or _state_dir() / "closer-core" / "rounds.jsonl")
    st = log.stat()
    key = (str(log), st.st_size, st.st_mtime_ns)
    if key in _REPAIR_INDEX:
        return _REPAIR_INDEX[key]
    out: dict[str, list[float]] = {}
    with log.open() as fh:
        for line in fh:
            if '"repair-dispatch"' not in line:
                continue
            if not line.endswith("\n"):
                continue  # the round being written now: read at the next review
            try:
                row = json.loads(line)
            except ValueError as exc:
                # A dropped dispatch would read as clean delivery: damaged evidence is unmeasured.
                raise ValueError(f"damaged repair-dispatch row in {log}: {exc}") from exc
            stamp = _iso_ts(row.get("ts"))
            if stamp is None:
                raise ValueError(f"repair-dispatch round without a readable ts in {log}")
            for item in row.get("items") or []:
                if isinstance(item, dict) and item.get("action") == "repair-dispatch":
                    out.setdefault(str(item.get("target") or ""), []).append(stamp)
    _REPAIR_INDEX.clear()
    _REPAIR_INDEX[key] = out
    return out


def _orphan_merges(path: Path | None = None) -> dict[str, list[float]]:
    """orphan PR target -> round end times at which the closer merged it or saw it merged (an empty list:
    an orphan PR it never merged), from the closer's rounds journal; cached like _repair_dispatches.
    """
    log = Path(path or _state_dir() / "closer-core" / "rounds.jsonl")
    st = log.stat()
    key = (str(log), st.st_size, st.st_mtime_ns)
    if key in _ORPHAN_INDEX:
        return _ORPHAN_INDEX[key]
    out: dict[str, list[float]] = {}
    with log.open() as fh:
        for line in fh:
            if '"pr"' not in line or not line.endswith("\n"):
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ValueError(f"damaged round in {log}: {exc}") from exc
            stamp = None
            for item in row.get("items") or []:
                if not isinstance(item, dict) or not isinstance(item.get("pr"), int):
                    continue
                target = str(item.get("target") or "")
                if not target.endswith(f"#{item['pr']}"):
                    continue  # an issue target: its closure row is the record
                merges = out.setdefault(target, [])
                raw_merge = item.get("merge")
                merge = raw_merge if isinstance(raw_merge, dict) else {}
                done = (
                    item.get("action") == "merge"
                    and merge.get("executed")
                    and not merge.get("blocked")
                )
                seen = item.get("action") == "complete" and item.get("verdict") != "UNMERGED"
                if done or seen:
                    stamp = stamp if stamp is not None else _iso_ts(row.get("ts"))
                    if stamp is None:
                        raise ValueError(f"orphan merge round without a readable ts in {log}")
                    merges.append(stamp)
    _ORPHAN_INDEX.clear()
    _ORPHAN_INDEX[key] = out
    return out


def clean_outcome(
    hook: str,
    *,
    now: float | None = None,
    path: Path | None = None,
    rounds_path: Path | None = None,
    db: Path | None = None,
    rows: dict[str, list[dict]] | None = None,
    repairs: dict[str, list[float]] | None = None,
    durable: Callable[[str, int], bool | None] | None = None,
    merges: dict[str, list[float]] | None = None,
) -> Callable[[str, int], bool | None]:
    """The clean-delivery reader for one hook (see the block above). Raises on an unreadable source:
    the caller prints the pair `unmeasured`, never a zero."""
    clock = time.time() if now is None else float(now)
    rows = _closer_rows(path, report_source_failures=True) if rows is None else rows
    repairs = _repair_dispatches(rounds_path) if repairs is None else repairs
    merges = _orphan_merges(rounds_path) if merges is None else merges
    if durable is None:  # an unreadable Brain is unmeasured; an unknown label stays unknown
        durable = _merge_durability(db, report_source_failures=True)
    success = CLEAN_SUCCESS.get(hook, frozenset({CLOSER_MET}))
    allowed = CLEAN_OWN_DISPATCHES.get(hook, 0)

    def disposition(row: dict) -> str:
        if _counted_met(row) and CLOSER_MET in success:
            return CLOSER_MET
        return str(row.get("disposition") or "")

    def read(target: str, since: int) -> bool | None:
        end = since + CLEAN_WINDOW_S
        if since + CLEAN_READ_S > clock:
            return None  # not due: read once, when a merge inside the window can carry its label
        if target not in rows and target in merges:  # an orphan PR: its own merge is the delivery
            orphan = int(target.rsplit("#", 1)[1])
            inside: list[dict[str, Any]] = [
                {"disposition": CLOSER_MET, "ts": t, "pr": orphan} for t in merges[target]
            ]
            inside = [r for r in inside if since <= r["ts"] <= end][:1]
        else:
            inside = [r for r in rows.get(target, []) if since <= float(r.get("ts") or 0) <= end]
        first = next((r for r in inside if r.get("disposition")), None)
        if first is None:
            return False  # nothing delivered inside the window
        got = disposition(first)
        if got == "obsolete":
            return None
        if got not in success:
            return False
        done_at = float(first.get("ts") or 0)
        for later in inside:
            if float(later.get("ts") or 0) > done_at and later.get("disposition") in CLOSER_NOT_MET:
                if disposition(later) not in success:
                    return False  # redone after its success
        if sum(1 for t in repairs.get(target, []) if since < t <= end) > allowed:
            return False  # a further repair anywhere in the window, before or after the success
        pr = first.get("pr")
        if isinstance(pr, int) and durable(target.rsplit("#", 1)[0], pr) is False:
            return False
        return True

    return read


def bar_for(hook: str, cid: str) -> dict[str, Any]:
    """The pair's pre-registered bar: the owner's (PREREGISTERED) where one exists, else CLEAN_BAR."""
    own = PREREGISTERED.get((hook, cid))
    if own:
        return {
            "kind": "owner",
            "alpha": own["alpha"],
            "effect": own["effect"],
            "invoke_n": own["per_arm"],
            "hold_n": own["per_arm"],
            "from": ARM_EPOCHS.get((hook, cid), 0),
            "stop": own["stop"],
            "lag_days": own.get("lag_days", JUDGE_AFTER_HOURS / 24),
        }
    case = PER_CASE_BAR.get((hook, cid))
    if case:
        return {"kind": "per_case", **case, "from": CLEAN_FROM, "stop": PER_CASE_STOP}
    stop = PAIR_STOP.get((hook, cid), CLEAN_STOP)
    if (hook, cid) in SHARED_DRAW:
        group, epoch = ONE_TEST[SHARED_DRAW[(hook, cid)]]
        shared = {"group": group, "from": epoch, "stop": stop}
        return {"kind": "clean", **CLEAN_BAR_EVEN, **shared}
    if (hook, cid) in EVEN_SPLIT:
        return {"kind": "clean", **CLEAN_BAR_EVEN, "stop": stop}
    return {"kind": "clean", **CLEAN_BAR, "stop": stop}


def frontend_catch(
    *, now: float | None = None, runs: list[dict] | None | bool = False
) -> Callable[[str, int], bool | None]:
    # `runs` is False (read them), None (unreadable) or the records; True is never passed.
    """frontend-verifier's per-case read: True when, inside CLEAN_WINDOW_S of the assignment, a
    frontend_verify.py run on the target's own branch FAILED and a later run at a different head
    PASSED (a UI defect caught and fixed); False otherwise, once the window has closed; None while it
    is open. Runs are matched as value_chain_monitor's usable step matches them (repository and the
    lanes' issue branch). `runs`: the records (False: read them); an unreadable record raises, so the
    pair prints `unmeasured`, never "not caught"."""
    import value_chain_monitor  # noqa: PLC0415 - one branch matcher for the row and the bar

    records = value_chain_monitor._frontend_runs() if runs is False else runs
    if records is None or isinstance(records, bool):
        raise OSError("frontend_verify.py's run record is unreadable")
    clock = time.time() if now is None else now

    def read(target: str, ts: int) -> bool | None:
        end = ts + CLEAN_WINDOW_S
        if end > clock:
            return None
        repo, _, number = target.partition("#")
        mine = sorted(
            (
                r
                for r in records
                if isinstance(r.get("ts"), (int, float))
                and ts <= r["ts"] <= end
                and str(r.get("repo") or "").lower() == repo.lower()
                and (m := value_chain_monitor._issue_branch().fullmatch(str(r.get("branch") or "")))
                and m.group(1) == number
            ),
            key=lambda r: r["ts"],
        )
        failed_heads: set[str] = set()
        for r in mine:
            if not r.get("ok"):
                failed_heads.add(str(r.get("head") or ""))
            elif any(h != str(r.get("head") or "") for h in failed_heads):
                return True  # a pass at a head other than SOME earlier failure's
        return False

    return read


def _per_case_reading(
    out: dict,
    bar: dict,
    *,
    now: float,
    entry: dict | None,
    ledger: dict | None,
    reader: Callable[[str, int], bool | None] | None,
    records: list[dict] | None,
) -> dict[str, Any]:
    """A PER_CASE_BAR pair: the invoked cases of its group in first-assignment order, each read once
    after its lag; PASS at `k` successes among the first `n` judged, NOT MET at `n` judged short of
    `k`, "condition never arrived" past stop + lag. Frozen in `entry["per_case_verdict"]`, results kept
    in `entry["per_case_results"]` (apart from the clean bar's keys, so the two never mix)."""
    frozen = (entry or {}).get("per_case_verdict")
    if isinstance(frozen, dict) and frozen.get("verdict"):
        out["frozen"] = frozen
        out["state"] = "never_arrived" if frozen["verdict"] == "never_arrived" else "decided"
        return out
    stop = _stop_ts(bar["stop"])
    lag = bar["lag_days"] * 86400
    try:
        if records is None:

            def pooled(since: int) -> list[dict]:
                first: dict[str, dict] = {}
                for hook, cid in bar["group"]:
                    for rec in arm_records(hook, cid, ledger=ledger, since=since):
                        if rec["target"] not in first or rec["ts"] < first[rec["target"]]["ts"]:
                            first[rec["target"]] = rec
                return sorted(first.values(), key=lambda r: r["ts"])

            # The cases start at the bar's start BEFORE the first-per-target pick, so a target
            # assigned before it (at any pooled hook) and invoked again inside it is still a case.
            # The arrival rate is the situation's, so it keeps the assignments before the start.
            rate_records = pooled(0)
            records = pooled(int(bar["from"]))
        else:
            rate_records = records
        rate = arrival_rate(rate_records, now=now)
        kept = entry.setdefault("per_case_results", {}) if entry is not None else {}
        judged: list[bool] = []
        pending = 0
        for rec in records:
            if rec["arm"] != "invoke" or rec["ts"] < bar["from"] or rec["ts"] > min(now, stop):
                continue
            if rec["ts"] + lag > now:
                pending += 1
                continue
            if rec["target"] in kept:
                got = kept[rec["target"]]
            else:
                if reader is None:
                    reader = (
                        frontend_catch(now=now)
                        if bar["reader"] == "frontend_catch"
                        else clean_outcome(out["hook"], now=now)
                    )
                got = reader(rec["target"], rec["ts"])
                kept[rec["target"]] = got  # the case's window is closed: this read is final
            if got is not None:
                judged.append(bool(got))
    except Exception as exc:  # noqa: BLE001 - an unreadable source is named, never a zero
        return {**out, "unmeasured": f"{type(exc).__name__}: {str(exc)[:120]}"}
    n, k = bar["n"], bar["k"]
    head = judged[:n]
    out.update(
        counts={"judged": len(judged), "success": sum(judged), "pending": pending}, rate=rate
    )
    verdict = None
    if sum(head) >= k:  # the first n can only add to it: the same verdict n would give
        verdict = {"verdict": "PASS"}
    elif len(head) >= n:
        verdict = {"verdict": "NOT MET"}
    elif now > stop + lag:
        verdict = {"verdict": "never_arrived"}
    if verdict is not None:
        frozen = {**verdict, "success": sum(head), "judged": len(head), "decided_at": int(now)}
        if entry is not None:
            entry["per_case_verdict"] = frozen
        out["frozen"] = frozen
        out["state"] = "never_arrived" if frozen["verdict"] == "never_arrived" else "decided"
        return out
    need = max(0, n - len(judged) - pending)
    if need and rate <= 0:
        out["reach"] = {"reachable": False, "projected": None, "need": need, "why": "no arrivals"}
    else:
        projected = now + (need / rate if need else 0) * 86400 + lag
        out["reach"] = {
            "reachable": projected <= stop,
            "projected": projected,
            "need": need,
            "why": "",
        }
    out["state"] = "reachable" if out["reach"]["reachable"] else "unreachable"
    return out


def _pooled_records(
    group: tuple[tuple[str, str], ...], *, ledger: dict | None, epoch: int | None = None
) -> list[dict]:
    """The arm assignments of capabilities that draw together, each target once, at its first.

    A record whose arm is not the shared draw's comes from an earlier, separate draw: it is another
    test's assignment (the split is a hash of the target, so dropping it favours neither arm)."""
    first: dict[str, dict] = {}
    for hook, cid in group:
        for rec in arm_records(hook, cid, ledger=ledger, epoch=epoch):
            if epoch is None and rec["arm"] != arm(hook, cid, rec["target"]):
                continue
            if rec["target"] not in first or rec["ts"] < first[rec["target"]]["ts"]:
                first[rec["target"]] = rec
    return sorted(first.values(), key=lambda r: r["ts"])


def _stop_ts(stop: str) -> float:
    return datetime.strptime(stop, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()


def arrival_rate(records: list[dict], *, now: float, since: float = 0) -> float:
    """First assignments per day over ARRIVAL_WINDOW_S (both arms), or since `since` if later."""
    start = max(now - ARRIVAL_WINDOW_S, since)
    span = now - start
    if span <= 0:
        return 0.0
    return sum(1 for r in records if start < r["ts"] <= now) / (span / 86400)


def arm_shares(hook: str, cid: str, status: str) -> dict[str, float]:
    """The expected share of eligible targets assigned to each experiment arm."""
    hold = HOLDBACK.get((hook, cid), ACTIVE_HOLDBACK)
    if status == "vetoed":
        return {"invoke": 0.0, "hold": 0.0}
    if status == "retired":  # arm(): a retired pair is invoked on its holdback share
        return {"invoke": hold, "hold": 1 - hold}
    return {"invoke": 1 - hold, "hold": hold}


def reach(
    bar: dict,
    counts: dict[str, dict[str, int]],
    rate_per_day: float,
    shares: dict[str, float],
    now: float,
) -> dict[str, Any]:
    """Project when both arms hold their n, from the measured arrival rate; compare with the stop."""
    stop = _stop_ts(bar["stop"])
    need = {
        "invoke": max(
            0, bar["invoke_n"] - counts["invoke"]["judged"] - counts["invoke"]["pending"]
        ),
        "hold": max(0, bar["hold_n"] - counts["hold"]["judged"] - counts["hold"]["pending"]),
    }
    days = 0.0
    for side, missing in need.items():
        if not missing:
            continue
        per_day = rate_per_day * shares[side]
        if per_day <= 0:
            return {
                "reachable": False,
                "projected": None,
                "need": need,
                "why": f"no {side} arrivals",
            }
        days = max(days, missing / per_day)
    projected = now + (days + bar["lag_days"]) * 86400
    return {"reachable": projected <= stop, "projected": projected, "need": need, "why": ""}


def _first_n(results: list[bool], n: int) -> tuple[int, int]:
    return sum(1 for r in results[:n] if r), min(n, len(results))


def bar_reading(
    hook: str,
    cid: str,
    cmp: dict,
    *,
    status: str,
    now: float,
    entry: dict | None = None,
    ledger: dict | None = None,
    reader: Callable[[str, int], bool | None] | None = None,
    records: list[dict] | None = None,
) -> dict[str, Any]:
    """One pair's bar, its counts on the bar's own measure, and whether its arrivals can reach it.

    A decision, once reached, is frozen in `entry["verdict_bar"]` (first n judged per arm in assignment
    order) and returned before any source is read: later observations, or a source that fails later,
    never change it, and a bar that stopped short is never revived. Each assignment's first
    closed-window result is kept in `entry["verdict_bar_results"]` and reused, so a label that lands
    later (a durability sweep) cannot change evidence already counted. Assignments after the stop
    date are not evidence; a first read after the stop still decides from those before it."""
    bar = bar_for(hook, cid)
    out: dict[str, Any] = {"hook": hook, "capability": cid, "bar": bar}
    if (hook, cid) in VERDICT_ELSEWHERE:
        return {**out, "state": "elsewhere", "where": VERDICT_ELSEWHERE[(hook, cid)]}
    if bar["kind"] == "per_case":
        return _per_case_reading(
            out, bar, now=now, entry=entry, ledger=ledger, reader=reader, records=records
        )
    # A pooled bar keeps its own evidence: a target's result under its earlier, separate draw is not it.
    group = bar.get("group")
    key = "preregistered" if bar["kind"] == "owner" else "pooled_bar" if group else "verdict_bar"
    frozen = (entry or {}).get(key)
    if isinstance(frozen, dict) and frozen.get("verdict"):
        out["frozen"] = frozen
        out["state"] = "never_arrived" if frozen["verdict"] == "never_arrived" else "decided"
        return out
    stop = _stop_ts(bar["stop"])
    try:
        if group and records is None:
            records = _pooled_records(group, ledger=ledger)
            rate = arrival_rate(_pooled_records(group, ledger=ledger, epoch=0), now=now)
        else:
            if records is None:
                records = arm_records(hook, cid, ledger=ledger)
            rate = arrival_rate(records, now=now, since=ARM_EPOCHS.get((hook, cid), 0))
        counts = {s: {"judged": 0, "success": 0, "pending": 0} for s in ("invoke", "hold")}
        results: dict[str, list[bool]] = {"invoke": [], "hold": []}
        if bar["kind"] == "owner":
            if "unmeasured" in cmp:
                return {**out, "unmeasured": cmp["unmeasured"]}
            for side in ("invoke", "hold"):
                arm = cmp[side]
                counts[side] = {
                    "judged": arm["judged"],
                    "success": arm["success"],
                    # at most: an assignment that is never judged still counts as on its way
                    "pending": max(0, arm.get("assigned", arm["judged"]) - arm["judged"]),
                }
                results[side] = list((cmp.get("results") or {}).get(side) or [])
        else:
            kept = entry.setdefault(f"{key}_results", {}) if entry is not None else {}
            for rec in records:
                if rec["ts"] < bar["from"] or rec["ts"] > min(now, stop):
                    continue
                tally = counts[rec["arm"]]
                if rec["ts"] + CLEAN_READ_S > now:
                    tally["pending"] += 1
                    continue
                if rec["target"] in kept:
                    got = kept[rec["target"]]
                else:
                    if reader is None:
                        reader = clean_outcome(hook, now=now)
                    got = reader(rec["target"], rec["ts"])
                    kept[rec["target"]] = got  # the window is closed: this read is final
                if got is None:
                    continue
                tally["judged"] += 1
                tally["success"] += int(got)
                results[rec["arm"]].append(bool(got))
    except Exception as exc:  # noqa: BLE001 - an unreadable source is named, never a zero
        return {**out, "unmeasured": f"{type(exc).__name__}: {str(exc)[:120]}"}
    out.update(counts=counts, rate=rate)
    frozen = None
    full = all(counts[s]["judged"] >= bar[f"{s}_n"] for s in ("invoke", "hold"))
    # A clean bar waits for the windows of assignments made before the stop to close.
    grace = CLEAN_READ_S if bar["kind"] == "clean" else 0
    if full:
        (a, n1), (c, n2) = (
            _first_n(results["invoke"], bar["invoke_n"]),
            _first_n(results["hold"], bar["hold_n"]),
        )
        p = fisher_one_sided(a, n1, c, n2)
        frozen = {
            "verdict": "PASS" if p < bar["alpha"] else "NOT MET",
            "invoke": [a, n1],
            "hold": [c, n2],
            "uplift": a / n1 - c / n2,
            "p": p,
        }
    elif now > stop + grace:
        frozen = {
            "verdict": "never_arrived",
            "judged": [counts["invoke"]["judged"], counts["hold"]["judged"]],
        }
    if frozen is not None:
        frozen["decided_at"] = int(now)
        if entry is not None and bar["kind"] == "clean":
            entry[key] = frozen  # the owner bar freezes through preregistered_readout
    out["frozen"] = frozen
    if frozen is not None:
        out["state"] = "never_arrived" if frozen["verdict"] == "never_arrived" else "decided"
        return out
    out["reach"] = reach(bar, counts, rate, arm_shares(hook, cid, status), now)
    out["state"] = "reachable" if out["reach"]["reachable"] else "unreachable"
    return out


def _day(ts: float | None) -> str:
    if ts is None:
        return "never"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def format_bar(reading: dict) -> str:
    """The bar's segment on the pair's review line."""
    bar = reading["bar"]
    if reading.get("state") == "elsewhere":
        return f"; verdict bar: read elsewhere, in {reading['where']}"
    if "unmeasured" in reading:
        return f"; verdict bar: unmeasured ({reading['unmeasured']})"
    if bar["kind"] == "per_case":
        return format_per_case(reading)
    if bar["kind"] == "owner":
        head = "; reach of the pre-registered bar: "
    else:
        lo, hi = bar["base_range"]
        others = ", ".join(c for _, c in bar.get("group", ()) if c != reading["capability"])
        head = (
            f"; verdict bar (clean delivery within {round(CLEAN_WINDOW_S / 86400)} d: success, no further "
            f"closer repair, not redone, not broken later): one-sided exact p < {bar['alpha']} at "
            f"{bar['invoke_n']} invoke and {bar['hold_n']} hold judged (power 0.8 for "
            f"+{round(bar['effect'] * 100)} pts at any hold rate {lo:.2f}-{hi:.2f}), from "
            f"{_day(bar['from'])}, stop {bar['stop']}"
            + (f", one test with {others}" if others else "")
            + ": "
        )
    frozen = reading.get("frozen")
    if frozen is not None and bar["kind"] == "owner":
        return ""  # preregistered_readout already prints the owner bar's frozen reading
    if frozen is not None:
        if frozen["verdict"] == "never_arrived":
            i, h = frozen["judged"]
            return head + (
                f"condition never arrived: {i} of {bar['invoke_n']} invoke, {h} of "
                f"{bar['hold_n']} hold judged"
            )
        return head + (
            f"uplift {frozen['uplift'] * 100:+.0f} pts, p {frozen['p']:.3f} (frozen at "
            f"{frozen['invoke'][1]} and {frozen['hold'][1]} judged): {frozen['verdict']}"
        )
    c, r = reading["counts"], reading["reach"]
    short = (
        f"short (invoke {c['invoke']['success']}/{c['invoke']['judged']} of {bar['invoke_n']}, "
        f"hold {c['hold']['success']}/{c['hold']['judged']} of {bar['hold_n']} judged; "
        f"{c['invoke']['pending'] + c['hold']['pending']} in their window); "
    )
    rate = f"arrivals {reading['rate'] * 7:.1f}/wk"
    if r["reachable"]:
        return head + short + f"{rate} -> projected {_day(r['projected'])}: reachable"
    why = r["why"] or f"projected {_day(r['projected'])}"
    return (
        head + short + f"{rate} -> {why}: cannot reach by {bar['stop']}, needs a better situation"
    )


def format_per_case(reading: dict) -> str:
    """A PER_CASE_BAR pair's segment on its review line."""
    bar = reading["bar"]
    pooled = sorted({h for h, _ in bar["group"]})
    head = (
        f"; verdict bar (per case, no hold arm; {bar['success']}: {bar['measure']}): PASS at >= "
        f"{bar['k']} {bar['success']} of the first {bar['n']} judged {bar['cases']}"
        + (f", pooled over {', '.join(pooled)}" if len(pooled) > 1 else "")
        + f", from {_day(bar['from'])}, stop {bar['stop']}: "
    )
    frozen = reading.get("frozen")
    if frozen is not None:
        if frozen["verdict"] == "never_arrived":
            return head + (
                f"condition never arrived: {frozen['judged']} of {bar['n']} judged "
                f"({frozen['success']} {bar['success']})"
            )
        return head + (
            f"{frozen['success']} {bar['success']} of the first {frozen['judged']} judged: "
            f"{frozen['verdict']}"
        )
    c, r = reading["counts"], reading["reach"]
    short = (
        f"short ({c['success']} {bar['success']} of {c['judged']} judged, {bar['n']} needed; "
        f"{c['pending']} in their window); arrivals {reading['rate'] * 7:.1f}/wk -> "
    )
    if r["reachable"]:
        return head + short + f"projected {_day(r['projected'])}: reachable"
    why = r["why"] or f"projected {_day(r['projected'])}"
    return head + short + f"{why}: cannot reach by {bar['stop']}, needs a better situation"


def format_reach_summary(readings: list[dict]) -> str:
    """The pass number: pairs whose bar can be reached by its stop at the measured arrival rate."""
    total = len(readings)
    reached = [r for r in readings if r.get("state") in ("reachable", "decided")]
    decided = sum(1 for r in readings if r.get("state") == "decided")
    short = [
        f"{r['capability']}@{r['hook']}"
        for r in readings
        if r.get("state") in ("unreachable", "never_arrived")
    ]
    unread = [f"{r['capability']}@{r['hook']}" for r in readings if "unmeasured" in r]
    elsewhere = [
        f"{r['capability']}@{r['hook']}" for r in readings if r.get("state") == "elsewhere"
    ]
    return (
        f"lane hooks: verdict bars reachable by their stop date at the measured arrival rate: "
        f"{len(reached)} of {total} hooked pairs (decided {decided}); read elsewhere: "
        f"{', '.join(elsewhere) if elsewhere else 'none'}; cannot reach, need a better "
        f"situation: {', '.join(short) if short else 'none'}"
        + (f"; unmeasured: {', '.join(unread)}" if unread else "")
    )


def veto(hook: str, capability: str, *, path: Path | None = None, clear: bool = False) -> dict:
    """Hold the pair back (or release it), with every note of its shared draw: vetoing one alone would
    leave the other in the text, and one test would hold two different interventions."""
    pair = (hook, capability)
    group = ONE_TEST[SHARED_DRAW[pair]][0] if pair in SHARED_DRAW else (pair,)
    with _state_lock(path):
        state = load_state(path)
        for h, cid in group:
            entry = state.setdefault(h, {}).setdefault(cid, {"status": "active"})
            entry["status"] = "active" if clear else "vetoed"
            entry.pop("retire_proposed_at", None)
            if not clear:
                entry.pop("retire_vetoed_at", None)
        save_state(state, path)
        return state[hook][capability]


def veto_retirement(
    hook: str,
    capability: str,
    *,
    path: Path | None = None,
    clear: bool = False,
    now: int | None = None,
) -> dict:
    """Veto a proposed retirement so the pair stays active (or clear that veto), with every note of
    its shared draw. Unlike `veto()`, this keeps the pair invoked on its active share and keeps
    collecting invoke-arm evidence."""
    pair = (hook, capability)
    group = ONE_TEST[SHARED_DRAW[pair]][0] if pair in SHARED_DRAW else (pair,)
    stamp = int(time.time()) if now is None else int(now)
    with _state_lock(path):
        state = load_state(path)
        for h, cid in group:
            entry = state.setdefault(h, {}).setdefault(cid, {"status": "active"})
            if clear:
                entry.pop("retire_vetoed_at", None)
            elif entry.get("status") == "vetoed":
                pass  # hold-back veto: retirement veto must not release invoke suppression
            else:
                entry["status"] = "active"
                entry.pop("retire_proposed_at", None)
                entry["retire_vetoed_at"] = stamp
        save_state(state, path)
        return state[hook][capability]


def _selftest() -> None:
    # Arms are deterministic: active invokes ~80%, retired ~20%, legacy states read as active.
    sides = [arm("closer:t", "cap", f"o/r#{n}") for n in range(400)]
    assert sides == [arm("closer:t", "cap", f"o/r#{n}") for n in range(400)]
    assert 290 < sides.count("invoke") < 350, sides.count("invoke")
    ret = [arm("closer:t", "cap", f"o/r#{n}", "retired") for n in range(400)]
    assert 50 < ret.count("invoke") < 110, ret.count("invoke")
    assert status_of({"h": {"c": {"status": "offered"}}}, "h", "c") == "active"
    assert status_of({"h": {"c": {"status": "required"}}}, "h", "c") == "active"
    assert status_of({}, "h", "c") == "active"
    assert all(arm("closer:t", "cap", f"o/r#{n}", "vetoed") == "hold" for n in range(20))
    # offer(): bound and not declined capabilities get an arm and a record; failures never raise.
    recorded = []
    answer = {
        "experiment_id": "advice:x",
        "capabilities": [
            {"capability_id": "a", "bound": True},
            {"capability_id": "b", "bound": True, "auto_declined": {"kind": "scope_too_small"}},
            {"capability_id": "c", "bound": False},
        ],
    }
    res = offer(
        "closer:t",
        target="o/r#1",
        repository="o/r",
        text="t",
        advise=lambda *a, **k: answer,
        recorder=lambda *a, **k: recorded.append((a, k)),
        state={},
    )
    assert res["declined"] == ["b"] and len(res["invoke"] + res["hold"]) == 1 and len(recorded) == 1
    boom = offer(
        "closer:t",
        target="o/r#1",
        repository="o/r",
        text="t",
        advise=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")),
        state={},
    )
    assert boom["invoke"] == [] and "advisor unavailable" in boom["error"]

    # decide(): short, propose, full, demote, keep.
    def cmp(i_ok, i_n, h_ok, h_n):
        c = {
            "invoke": {"judged": i_n, "success": i_ok, "rate": i_ok / i_n},
            "hold": {"judged": h_n, "success": h_ok, "rate": h_ok / h_n},
        }
        se = math.sqrt(
            c["invoke"]["rate"] * (1 - c["invoke"]["rate"]) / i_n
            + c["hold"]["rate"] * (1 - c["hold"]["rate"]) / h_n
        )
        c.update(uplift=c["invoke"]["rate"] - c["hold"]["rate"], needed=max(MIN_UPLIFT, 2 * se))
        return c

    assert decide(cmp(9, 10, 5, 10), "active") == "short"
    assert decide(cmp(36, 40, 20, 40), "active") == "keep"
    assert decide(cmp(20, 40, 20, 40), "active") == "retire"  # no uplift at full size
    assert decide(cmp(20, 40, 24, 40), "active") == "retire"
    assert decide(cmp(36, 40, 20, 40), "retired") == "reactivate"
    assert decide(cmp(21, 40, 20, 40), "retired") == "keep"
    assert decide({"unmeasured": "x"}, "active") == "unmeasured"
    # review(): a retirement applies after PROPOSAL_DAYS, a veto stops it, lines name both arms.
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "s.json"
        flat = lambda h, c: cmp(20, 40, 22, 40)  # noqa: E731
        r1 = review(now=1000, hooks={"closer:t": ["a"]}, path=p, compare_fn=flat)
        assert r1["rows"][0]["decision"] == "retire" and "applies in 7 d" in r1["lines"][0], r1[
            "lines"
        ]
        r2 = review(
            now=1000 + PROPOSAL_DAYS * 86400, hooks={"closer:t": ["a"]}, path=p, compare_fn=flat
        )
        assert load_state(p)["closer:t"]["a"]["status"] == "retired", r2["lines"]
        good = lambda h, c: cmp(36, 40, 20, 40)  # noqa: E731
        r2b = review(now=1000 + 8 * 86400, hooks={"closer:t": ["a"]}, path=p, compare_fn=good)
        assert r2b["rows"][0]["decision"] == "reactivate", r2b["lines"]
        assert load_state(p)["closer:t"]["a"]["status"] == "active"
        # Vetoing a proposed retirement keeps the pair active and collecting invoke-arm evidence.
        r2c = review(now=1000 + 9 * 86400, hooks={"closer:t": ["a"]}, path=p, compare_fn=flat)
        assert r2c["rows"][0]["decision"] == "retire"
        assert "veto-retirement closer:t a" in r2c["lines"][0]
        veto_retirement("closer:t", "a", path=p, now=1000 + 10 * 86400)
        r2d = review(
            now=1000 + (9 + PROPOSAL_DAYS) * 86400,
            hooks={"closer:t": ["a"]},
            path=p,
            compare_fn=flat,
        )
        assert r2d["rows"][0]["status"] == "active" and r2d["rows"][0]["decision"] == "keep"
        assert "invoke" in [
            arm("closer:t", "a", f"o/r#{n}", status_of(load_state(p), "closer:t", "a"))
            for n in range(20)
        ]
        veto("closer:t", "a", path=p)
        r3 = review(now=1000 + 20 * 86400, hooks={"closer:t": ["a"]}, path=p, compare_fn=good)
        assert r3["rows"][0]["status"] == "vetoed" and r3["rows"][0]["decision"] == "keep"
        empty = review(now=1, hooks={}, path=p, compare_fn=good)
        assert empty["lines"] == [
            "lane hooks: none bound (no `<lane>:<decision>` surface binds a capability)"
        ]
    # failure gaps: an empty list says so, an unreadable source says unmeasured (never silence).
    drained = {"status": "ok", "baseline": 0.25, "judged": 40, "rows": []}
    assert format_gaps(drained)[1] == "  no closer decision point fails above baseline"
    with tempfile.TemporaryDirectory() as tmp:
        missing = gaps_report(rounds_path=Path(tmp) / "none.jsonl", outcome=lambda *a: None)
    assert missing["status"] == "unmeasured" and "unmeasured" in missing["lines"][0]
    assert not _is_decision("wait-repair") and not _is_decision("followup")
    assert _is_decision("repair-dispatch") and GAP_INFRA.search("REST allowance exhausted")

    # An arm inside its outcome window is maturing, never judged; the line's size is finite.
    day, now = 86400, 10 * 86400
    young_old = {
        "cap": {
            "event_history": [
                {
                    "timestamp": now - 3 * day,
                    "metadata": {"lane_hook": "h:x", "arm": "hold", "target": "o/r#1"},
                },
                {
                    "timestamp": now - 3600,
                    "metadata": {"lane_hook": "h:x", "arm": "hold", "target": "o/r#2"},
                },
            ]
        }
    }
    matured = compare("h:x", "cap", outcome=lambda t, ts: True, ledger=young_old, now=now)
    assert matured["hold"]["judged"] == 1 and matured["hold"]["maturing"] == 1
    assert per_arm_needed(None) is None and per_arm_needed(0.65) == 182
    # role_disagreement: short prints a count, measured prints both rates, unreadable is unmeasured.
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "rounds.jsonl"
        stamp = datetime.fromtimestamp(now - 3 * day).astimezone().isoformat()
        hooks = [
            {"invoke": ["role-triage"]},
            {"hold": ["role-triage"]},
            {"not_applicable": ["role-triage"]},  # work_now in the corpus below
            {"not_applicable": ["role-triage"], "triage_class": "defer"},  # recorded by the lane
            {"not_applicable": ["role-triage"]},  # never triaged: counted, excluded
        ]
        log.write_text(
            "\n".join(
                json.dumps({"ts": stamp, "items": [{"target": f"o/r#{n}", "lane_hook": hook}]})
                for n, hook in enumerate(hooks)
            )
        )
        corpus = Path(tmp) / "triage-shadow.jsonl"
        corpus.write_text(
            json.dumps(
                {
                    "ts": int((now - 4 * day) * 1e9),
                    "triage_valid": True,
                    "live_proposal": True,
                    "recommendations": [{"target": "o/r#2", "action": "work_now"}],
                }
            )
        )

        def measured(min_judged: int, ok: Callable[[str, int], bool | None]) -> dict:
            return triage_disagreement(
                min_judged=min_judged,
                min_gap=0.1,
                window_days=90,
                now=now,
                path=log,
                corpus=corpus,
                outcome=ok,
            )

        short = measured(3, lambda t, ts: True)
        assert short["state"] == "short" and short["line"].startswith("unmet: 1 of 3 judged")
        assert "1 flagged / 2 triaged-unflagged / 2 untriaged / 0 withheld starts" in short["line"]
        worse = measured(
            1, lambda t, ts: t in {"o/r#2", "o/r#3"}
        )  # invoke fails; unflagged both ok
        assert worse["state"] == "predictive" and "flagged 0/1 = 0%" in worse["line"]
        same = measured(1, lambda t, ts: True)
        assert same["state"] == "not_predictive" and same["met"] is False
        corpus.unlink()  # a not-flagged start cannot be classified: unmeasured, never untriaged
        assert measured(2, lambda t, ts: True)["met"] is None
    print(
        "lane_hooks selftest OK (deterministic arms, offer never raises, decide, review, veto, gaps,"
        " maturing, role_disagreement)"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("review", help="apply due proposals, file new ones, print FYI lines")
    sub.add_parser("gaps", help="closer decision points failing above baseline (FYI)")
    cov = sub.add_parser(
        "coverage", help="lane-fit capabilities under a live comparison (pass number)"
    )
    cov.add_argument(
        "--json", action="store_true", help="machine form, for the fleet status dashboard"
    )
    v = sub.add_parser(
        "veto", help="hold this capability back at this hook (never invoke until --clear)"
    )
    v.add_argument("hook")
    v.add_argument("capability")
    v.add_argument("--clear", action="store_true")
    vr = sub.add_parser(
        "veto-retirement",
        help="veto a proposed retirement and keep this capability active (until --clear)",
    )
    vr.add_argument("hook")
    vr.add_argument("capability")
    vr.add_argument("--clear", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        _selftest()
        return 0
    if args.cmd == "gaps":
        print("\n".join(gaps_report()["lines"]))
        return 0
    if args.cmd == "coverage":
        out = coverage()
        if args.json:
            missing = [
                {"capability": r["capability"], "first_missing_step": r["stops_at"]}
                for r in out["rows"]
                if r["stops_at"]
            ]
            print(json.dumps({**out, "missing": missing}, sort_keys=True))
        else:
            print("\n".join(format_coverage(out)))
        return 0
    if args.cmd == "veto":
        print(json.dumps(veto(args.hook, args.capability, clear=args.clear)))
        return 0
    if args.cmd == "veto-retirement":
        print(json.dumps(veto_retirement(args.hook, args.capability, clear=args.clear)))
        return 0
    result = review(write=not args.dry_run)
    print("\n".join(result["lines"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
