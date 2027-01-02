#!/usr/bin/env python3
"""Observer findings become bounded agent issues, and the issue records whether a repair followed.

WHY (2026-12-13, value-chain rows of the same date). Two observers judge every live capability row
and name the ones that are broken, and nothing acted on what they named:

- `capability_activation_audit` (daily) names rows that cannot fire: `entrypoint_missing`,
  `entrypoint_no_caller`, `no_heartbeat` and the rest. Its own history shows 1-6 such rows on most
  days from 2026-11-02 to 2026-12-04, each reported daily for up to 26 days before anyone repaired it.
- `capability_firing_monitor` (weekly) names rows that stopped firing (`regressed`), never fired, or
  are retired and still invoked. On 2026-12-12 it named 3 regressed and 3 retired-but-invoked rows.

Both rows read `acted_on 0` in `switch_review.py --text-out`: the findings reached a report and
stopped there. The outcome an observer exists for is a REPAIR it caused, not a report.

WHAT THIS DOES. After each observer run (orchestrate.sh calls `reconcile` right after the step that
wrote the artifact), every finding the artifact names becomes ONE issue in stranske/Orchestrator,
keyed by a body marker `<!-- instrument-finding:<instrument>:<capability>:<kind> -->`, labelled
`instrument-finding` and `priority:medium` so the opener lane starts it like any other agent issue.
The issue is the observer's: it closes when the observer no longer reports the finding, and it
reopens when a later run reports it again (closer-core holds it through
`keepalive_supervisor.CLOSURE_HOLD_LABELS`, so a PR that only mentions it cannot close it as
delivered). An issue someone closed as `not_planned` is left closed: that is a decision, and
reopening it every run would be a loop.

WHAT IT RECORDS (`$ORCH_STATE_DIR/instrument-findings.json`, read by `value_chain_monitor`). Per
finding: the issue, when it opened, when the observer last reported it, when it cleared, and the
merged pull requests that reference the issue. From those, per observer, in the window:
- acted_on: findings with a merged PR that references their issue, merged after the issue opened;
- outcome: acted-on findings the observer has since stopped reporting (the repair it caused);
- outcome_success: those that are still cleared now (not reported again since);
- outcome_open: acted on, still reported.
A finding that cleared with no referencing PR is counted as `cleared_unattributed`, never as an act.

Human involvement: none. The issues are agent work; nothing waits on the owner.

Latched-gate answers (the open-issue set is a gate on nothing, but it is a counter):
1. What decrements it? This module, closing an issue on the first observer run that no longer
   reports its finding. 2. It runs whatever the open count is: no cap, no precondition. 3. The
   measuring and draining populations are the same artifact of the same run. 4. Drained, it prints
   `findings 0; open issues 0; closed N this run` (tested), and a stale or unmeasured artifact
   prints `skipped: <reason>` and changes nothing, because an unread observer cannot clear a
   finding (unknown is not false). The key space is bounded by the ledger (one issue per
   instrument x capability x kind), so the open set cannot grow without bound.

Kill switch: `ORCH_INSTRUMENT_FINDING_ISSUES=0` (no GitHub write, no record write). Rollback: remove
the two `instrument_findings.py reconcile` lines from orchestrate.sh; the issues are ordinary issues.

    python3 instrument_findings.py reconcile --instrument capability-firing-monitor [--dry-run]
    python3 instrument_findings.py status

A value-chain issue stays open while a column its finding compared is unread (`held_by_unread`,
stranske/Orchestrator#1954). What ends that hold: the column is read again, or the issue is closed
(by the repair's own PR, which works while the hold stands, also when the repair leaves the column
unmeasured on purpose). The run prints `held_unread N`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

REPO = "stranske/Orchestrator"
LABEL = "instrument-finding"
PRIORITY_LABEL = "priority:medium"
KILL_SWITCH = "ORCH_INSTRUMENT_FINDING_ISSUES"
RECORD_NAME = "instrument-findings.json"
WINDOW_DAYS = 30
# An artifact older than this cannot clear anything: the reconciler runs right after its observer,
# so a stale artifact means the observer did not run, not that the finding went away.
MAX_ARTIFACT_AGE_S = 2 * 86400
MARKER_PREFIX = "<!-- instrument-finding:"

ACTIVATION = "capability-activation-audit"
FIRING = "capability-firing-monitor"
# The value-chain monitor (2026-12-21, owner decision F5): a row whose chain is `inconsistent` (a step
# above its upstream, or two readers of one population disagreeing) is a defect in the row's READER,
# not in the capability. Every such row is filed for an agent (owner decision 2026-12-22), from the
# weekly switch review's artifact; capability_improvement also holds it back from the owner.
VALUE_CHAIN = "value-chain-monitor"
# The age of the hosted route weights (2026-12-22, owner decision). From 2026-10-24 to 11-10 every
# export crashed and nothing said so: past 14 days the hosted copy is ignored, and 7 of the 14 static
# fallbacks in 90 days fell in those last days. Read from GitHub, so a crashing exporter cannot hide it.
PUBLICATION = "route-weights-publication"
# An agent whose real pass rate clearly fell when its main model changed (owner decision 2026-12-23).
# Whether to go back is the owner's choice, so the issue is labelled `needs-human`: no agent starts it.
MODEL_CHANGE = "model-change-review"
EXTRA_LABELS = {MODEL_CHANGE: ("needs-human",)}
ARTIFACTS = {
    ACTIVATION: "capability-activation.json",
    FIRING: "capability-firing-monitor.json",
    VALUE_CHAIN: "switch-review.json",
    PUBLICATION: "route-weights-publication.json",
    MODEL_CHANGE: "model-change-review.json",
}
FIRING_KINDS = ("regressed", "never_fired", "retired_but_invoked")

Gh = Callable[[list[str]], tuple[bool, str, str]]


def _utc(ts: int) -> datetime:
    return datetime.fromtimestamp(int(ts), timezone.utc)


def _state_dir() -> Path:
    return Path(os.environ.get("ORCH_STATE_DIR", str(Path.home() / ".codex" / "orchestrator")))


CHECKOUT_OVERRIDE = "ORCH_INSTRUMENT_FINDINGS_FROM_CHECKOUT"
LIVE_STATE_DIR = Path.home() / ".codex" / "orchestrator"
# Written only by `stamp-artifact` from the deployed exec mirror (orchestrate.sh, right after the
# observer step). A reconcile on the live state dir refuses an artifact without this stamp, so a
# checkout that overwrites the JSON cannot clear issues on the next tick.
OBSERVER_EXEC_MIRROR = "observer_exec_mirror"


def live_state_refusal(
    state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    mirror_shape: Callable[[], str | None] | None = None,
) -> str | None:
    """Why this tree must not reconcile against the LIVE state, or None when it may.

    Only the deployed exec mirror (the tick) reconciles the live record and the issues. On
    2026-12-20 an agent working issue #1923 in a worktree ran the firing monitor with `--record` and
    then `reconcile` from its UNMERGED branch, against the live state dir: the run closed five of the
    six open finding issues, four of them findings that agent never touched. A checkout reconciling
    a scratch state dir (every test) is unaffected; `ORCH_INSTRUMENT_FINDINGS_FROM_CHECKOUT=1` is
    the deliberate exception.
    """
    environ = os.environ if env is None else env
    if environ.get(CHECKOUT_OVERRIDE, "").strip() == "1":
        return None
    target = Path(state_dir) if state_dir is not None else _state_dir()
    try:
        if target.resolve() != LIVE_STATE_DIR.resolve():
            return None
    except OSError as exc:
        # Unknown is not "not live": a path that cannot be resolved must not license a write.
        return f"refused: could not resolve the state dir ({exc}); set {CHECKOUT_OVERRIDE}=1 to override"
    if mirror_shape is None:
        import env_prereq  # noqa: PLC0415 - which tree this is, asked once at the write

        mirror_shape = env_prereq.exec_mirror_shape
    if mirror_shape() is not None:
        return None
    return (
        "refused: a checkout may not reconcile the live state dir (only the deployed tick does, "
        f"right after its own observer run); set {CHECKOUT_OVERRIDE}=1 to override"
    )


def live_artifact_refusal(
    instrument: str,
    state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    mirror_shape: Callable[[], str | None] | None = None,
) -> str | None:
    """Why this reconcile may not trust the observer artifact on the live state dir, or None."""
    environ = os.environ if env is None else env
    if environ.get(CHECKOUT_OVERRIDE, "").strip() == "1":
        return None
    target = Path(state_dir) if state_dir is not None else _state_dir()
    try:
        if target.resolve() != LIVE_STATE_DIR.resolve():
            return None
    except OSError as exc:
        # Unknown is not "not live": a path that cannot be resolved must not license a write.
        return f"refused: could not resolve the state dir ({exc}); set {CHECKOUT_OVERRIDE}=1 to override"
    if mirror_shape is None:
        import env_prereq  # noqa: PLC0415

        mirror_shape = env_prereq.exec_mirror_shape
    shape = mirror_shape()
    if shape is None:
        return (
            "refused: a checkout may not reconcile the live state dir (only the deployed tick does, "
            f"right after its own observer run); set {CHECKOUT_OVERRIDE}=1 to override"
        )
    path = target / ARTIFACTS[instrument]
    try:
        artifact = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        return f"refused: {path.name} unread ({type(exc).__name__})"
    if not isinstance(artifact, dict):
        return f"refused: {path.name} unread (not a JSON object)"
    if artifact.get(OBSERVER_EXEC_MIRROR) != shape:
        return (
            f"refused: {path.name} was not stamped by the deployed observer "
            f"({OBSERVER_EXEC_MIRROR} missing or stale)"
        )
    return None


def stamp_observer_artifact(
    instrument: str,
    *,
    state_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
    mirror_shape: Callable[[], str | None] | None = None,
) -> dict:
    """Mark the observer artifact as produced by this deployed tick step. Checkout trees refuse."""
    environ = os.environ if env is None else env
    result: dict[str, Any] = {"instrument": instrument}
    refusal = live_state_refusal(state_dir, environ, mirror_shape)
    if refusal:
        return {**result, "skipped": refusal}
    if mirror_shape is None:
        import env_prereq  # noqa: PLC0415

        mirror_shape = env_prereq.exec_mirror_shape
    shape = mirror_shape()
    if shape is None:
        return {**result, "skipped": "not the deployed observer tree"}
    path = (state_dir or _state_dir()) / ARTIFACTS[instrument]
    try:
        artifact = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        return {**result, "skipped": f"{path.name} unread ({type(exc).__name__})"}
    if not isinstance(artifact, dict):
        return {**result, "skipped": f"{path.name} unread (not a JSON object)"}
    artifact[OBSERVER_EXEC_MIRROR] = shape
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(artifact, indent=1, sort_keys=True) + "\n")
    tmp.replace(path)
    return {**result, "stamped": shape, "path": str(path)}


def enabled(env: Mapping[str, str] | None = None) -> bool:
    return (os.environ if env is None else env).get(KILL_SWITCH, "1").strip() != "0"


def marker(instrument: str, capability: str, kind: str) -> str:
    return f"{MARKER_PREFIX}{instrument}:{capability}:{kind} -->"


def key(instrument: str, capability: str, kind: str) -> str:
    return f"{instrument}:{capability}:{kind}"


# ----------------------------------------------------------------------------------------------
# Findings: what the observer's artifact names. Pure functions of the artifact.
# ----------------------------------------------------------------------------------------------


def activation_findings(artifact: Mapping[str, Any]) -> list[dict]:
    """One finding per defect on each audited row the audit judged unreachable (its `blocked`)."""
    out = []
    for row in artifact.get("rows") or []:
        if not isinstance(row, dict) or not row.get("audited") or row.get("reachable"):
            continue
        cid = str(row.get("capability_id") or "")
        if not cid:
            continue
        for kind in row.get("defects") or ["unreachable"]:
            out.append(
                {
                    "capability_id": cid,
                    "kind": str(kind),
                    "detail": {
                        "entrypoint": row.get("entrypoint"),
                        "status": row.get("status"),
                        "notes": list(row.get("notes") or [])[:5],
                    },
                }
            )
    return out


def firing_findings(artifact: Mapping[str, Any]) -> list[dict]:
    """`regressed`, `never_fired` and `retired_but_invoked`. `overdue` alone is not filed: it fires
    on one late tick (research-scheduler at 0.3 d against 0.25 d on 2026-12-12); `regressed` is the
    persisted form of the same silence."""
    out = []
    for kind in FIRING_KINDS:
        for item in artifact.get(kind) or []:
            cid = item if isinstance(item, str) else (item or {}).get("capability_id")
            if not cid:
                continue
            detail = {} if isinstance(item, str) else dict(item)
            if kind == "retired_but_invoked":
                calls = detail.pop("invocations", None) or []
                detail["invocation_count"] = len(calls)
                detail["last_invocation"] = max(
                    (int(c.get("timestamp") or 0) for c in calls if isinstance(c, dict)),
                    default=None,
                )
            detail.pop("capability_id", None)
            out.append({"capability_id": str(cid), "kind": kind, "detail": detail})
    return out


def value_chain_findings(artifact: Mapping[str, Any]) -> list[dict] | None:
    """One `inconsistent_chain` finding per inconsistent row (owner decision 2026-12-22, "file all").
    None when the artifact carries no integrity verdicts (the section is absent, disabled, or
    predates them), no rows counted, or rows built after the whole input read failed: unknown, so nothing
    can be opened or cleared on it."""
    section = artifact.get("value_chain")
    if not isinstance(section, Mapping) or not isinstance(section.get("integrity"), Mapping):
        return None
    # The rows integrity COUNTED, not the displayed ones: display can hide every row it judged.
    if not section["integrity"].get("rows") or section.get("inputs_unread"):
        return None
    out = []
    for item in section["integrity"].get("inconsistent_rows") or []:
        out.append(
            {
                "capability_id": str(item["capability"]),
                "kind": "inconsistent_chain",
                "detail": {"violations": list(item.get("violations") or [])},
                "columns": list(item.get("columns") or []),
            }
        )
    return out


def unread_columns(artifact: Mapping[str, Any]) -> dict[str, list[str]]:
    """capability -> the chain columns this run could not read, over every row the integrity section
    counted, including the rows hidden from display."""
    integrity = (artifact.get("value_chain") or {}).get("integrity") or {}
    return {str(k): list(v) for k, v in (integrity.get("unread") or {}).items()}


def held_by_unread(rec: Mapping[str, Any], unread: Mapping[str, Sequence[str]]) -> bool:
    """A finding is held only by a column it compared: a step that never was measured says nothing
    about it. A record that predates `columns` is held by any unread one."""
    missing = set(unread.get(rec["capability_id"]) or ())
    return bool(missing & set(rec["columns"]) if rec.get("columns") else missing)


def publication_findings(artifact: Mapping[str, Any]) -> list[dict]:
    """The hosted copy of the route weights is old enough that its consumer will soon stop using it."""
    if not artifact.get("stale"):
        return []
    return [
        {
            "capability_id": "route-weights-export",
            "kind": "publication_stale",
            "detail": {k: v for k, v in artifact.items() if k != "stale"},
        }
    ]


def model_change_findings(artifact: Mapping[str, Any]) -> list[dict]:
    """One finding per clear drop that no model decision has answered, keyed by agent and model."""
    import model_change_review  # noqa: PLC0415 - the comparison's owner says what is still open

    return [
        {
            "capability_id": row["agent"],
            "kind": f"pass_rate_dropped_on_{row['model']}",
            "detail": {k: v for k, v in row.items() if k != "read_at"},
        }
        for row in model_change_review.findings(artifact)
    ]


def read_findings(
    instrument: str, *, state_dir: Path | None = None, now: int | None = None
) -> dict:
    """{"findings": [...], "generated_at": ts} or {"skipped": reason}. Never an empty list for an
    artifact that could not be read: that would close every issue on a broken read."""
    now = int(time.time()) if now is None else now
    path = (state_dir or _state_dir()) / ARTIFACTS[instrument]
    try:
        artifact = json.loads(path.read_text())
        stamp = int(artifact["generated_at"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"skipped": f"{path.name} unread ({type(exc).__name__})"}
    if now - stamp > MAX_ARTIFACT_AGE_S:
        return {"skipped": f"{path.name} is {(now - stamp) / 86400:.1f} d old"}
    if str(artifact.get("ledger_measurement") or "measured").startswith("unmeasured"):
        return {"skipped": f"{path.name}: the observer could not read its ledger"}
    if instrument == FIRING and artifact.get("retired_but_invoked_measurement") not in (
        None,
        "measured",
    ):
        # The other two kinds are measured; drop only the unmeasured one, never clear its issues.
        artifact = {**artifact, "retired_but_invoked": None}
    if instrument == VALUE_CHAIN:
        chain_findings = value_chain_findings(artifact)
        if chain_findings is None:
            return {"skipped": f"{path.name} carries no value-chain integrity verdicts"}
        return {
            "findings": chain_findings,
            "generated_at": stamp,
            "unmeasured_kinds": [],
            "unread_columns": unread_columns(artifact),
        }
    if instrument == PUBLICATION:
        if not isinstance(artifact.get("stale"), bool):
            return {"skipped": f"{path.name}: the publication's age was not measured"}
        return {
            "findings": publication_findings(artifact),
            "generated_at": stamp,
            "unmeasured_kinds": [],
        }
    if instrument == MODEL_CHANGE:
        try:
            dropped = model_change_findings(artifact)
        except (KeyError, TypeError, AttributeError) as exc:
            return {"skipped": f"{path.name} unread ({type(exc).__name__})"}
        return {"findings": dropped, "generated_at": stamp, "unmeasured_kinds": []}
    findings = (
        activation_findings(artifact) if instrument == ACTIVATION else firing_findings(artifact)
    )
    unmeasured = (
        ["retired_but_invoked"]
        if instrument == FIRING and artifact.get("retired_but_invoked") is None
        else []
    )
    return {"findings": findings, "generated_at": stamp, "unmeasured_kinds": unmeasured}


# ----------------------------------------------------------------------------------------------
# Issue text
# ----------------------------------------------------------------------------------------------

_WHY = {
    ACTIVATION: (
        "The daily capability activation audit (`src/capability_activation_audit.py`) judges the "
        "live ledger row `{cid}` unable to fire: defect `{kind}`. A capability that cannot fire is "
        "this repository's founding defect (built and never invoked; CLAUDE.md section 0)."
    ),
    FIRING: (
        "The weekly capability firing monitor (`src/capability_firing_monitor.py`) reports `{cid}` "
        "as `{kind}`: {meaning}"
    ),
    VALUE_CHAIN: (
        "The weekly value-chain monitor (`src/value_chain_monitor.py`, run by `switch_review.py`) "
        "judges `{cid}`'s row `inconsistent`: a downstream count is above its upstream one, or two "
        "readers of the same population disagree. The two columns count different units (runs and "
        "days, edges and runs), so the row's grade means nothing, and capability_improvement will "
        "not ask the owner about `{cid}` until its reader is repaired."
    ),
    PUBLICATION: (
        "The route weights the fleet's hosted delegation policy reads (branch `exports/route-weights`) "
        "were last published more than half the policy's 14-day freshness limit ago. Past that limit "
        "the policy ignores them and falls back to its static order, silently. It happened from "
        "2026-10-24 to 2026-11-10, when every export crashed."
    ),
    MODEL_CHANGE: (
        "`{cid}`'s share of implement runs rated PASS fell when its main model changed (`{kind}`), by "
        "more than chance explains and after subtracting the change other agents saw in the same weeks "
        "(`src/model_change_review.py`). Nothing has been switched: whether to keep the model is the "
        "owner's decision."
    ),
}
_FIRING_MEANING = {
    "regressed": "it fired before and has been silent past its tolerance with no movement.",
    "never_fired": "it is live and has never recorded an invocation.",
    "retired_but_invoked": "its ledger row is retired and code still records invocations of it.",
}
_TASKS = {
    ACTIVATION: [
        "Reproduce: `python3 src/capability_activation_audit.py --json` and read the `{cid}` row "
        "(`defects`, `entrypoint`, `heartbeat`, `notes`).",
        "Find the first break: the declared entrypoint is missing or moved, nothing calls it, or it "
        "runs without emitting its heartbeat. Read `ARCHITECTURE.md` and the row's ledger notes "
        "first (`python3 src/capabilities.py --json show {cid}`).",
        "Repair that break in code: wire the caller, emit the heartbeat at the entrypoint the row "
        "declares, or correct the declared entrypoint in `capabilities.py` where the code moved "
        "(cite where it lives now).",
        "Add a test that fails while the defect is present and passes with the fix; show the "
        "deliberate break and its revert in the PR body.",
    ],
    FIRING: [
        "Reproduce: `python3 src/capability_firing_monitor.py --json` and read `{cid}` under "
        "`{kind}` and `silence_evidence`.",
        "Decide which of two it is, with numbers: (a) the capability's own situation occurred in "
        "the silence window and it did not fire (a wiring defect), or (b) the situation did not "
        "occur. Count the situation from live data (the Brain, GitHub, the lanes' artifacts), "
        "never from invocations (CLAUDE.md section 6).",
        "For (a): repair the first broken step in code and add a test that fails on the old "
        "wiring (deliberate break and revert in the PR body). For `retired_but_invoked`: stop the "
        "code path that still credits the retired row, or show it is a different capability.",
        "For (b): change no code; post the measured situation count and the query that produced "
        "it as a comment on this issue. The finding stays open for the owner's capability program.",
    ],
    VALUE_CHAIN: [
        "Reproduce: `python3 src/switch_review.py --text-out /tmp/sr.md` and read the "
        "`inconsistent: {cid}` line under `## Capability value chain`, then the `{cid}` row.",
        "For each violation, find what each of the two columns counts (the reader in "
        "`value_chain_monitor.py` that sets it, and the record it reads). Name the unit of each.",
        "Repair the reader so both columns count the same unit from the capability's own record "
        "(the population a step counts must be a subset of the step before it). Where no own "
        "record exists, say so in the PR and leave the column unmeasured (None), never a guess.",
        "Add a test that builds the row from records with the old units and fails on the old "
        "reader; show the deliberate break and its revert in the PR body.",
    ],
}
_TASKS[PUBLICATION] = [
    "Reproduce: `python3 src/route_weights_export.py --publication-gap` and read `gap_days`.",
    "Read `route-weights-export.log` and the `.fail-route-weights-export` hint in the state dir, and "
    "name what stops the publication: a crash, a refused guard, a push that fails, or a tick that "
    "never reaches the step.",
    "Repair that break and add a test that fails on the old code (deliberate break and revert in the "
    "PR body). Never publish by hand and never loosen the publication guard.",
]
_TASKS[MODEL_CHANGE] = [
    "Read the comparison: `python3 src/model_change_review.py`, the `{cid}` line.",
    "Decide whether `{cid}` keeps the model or goes back (Workflows `.github/agents/model-table.json`, "
    "then its copy `src/model_table.py`).",
    "Record the decision, either way: `python3 src/model_change_review.py cite --agent {cid} "
    "--model <model> --decision <link>`. This issue then closes at the next weekly review.",
]
_NON_GOALS = [
    "Do not edit the observer that reported this (`capability_activation_audit.py`, "
    "`capability_firing_monitor.py`), its tolerances, or the row's declared cadence to make the "
    "finding disappear.",
    "Do not retire, expire or change the lifecycle status of any capability row; that is the "
    "owner's decision.",
    "Do not change the default of any `ORCH_*` flag.",
    "No new capability, monitor or report.",
    "Do not run the observer with `--record` or `src/instrument_findings.py reconcile` yourself: "
    "the deployed tick runs both after the merge, and a run from your branch writes live records "
    "from unmerged code.",
]


def issue_title(finding: Mapping[str, Any], instrument: str) -> str:
    return f"[instrument-finding] {finding['capability_id']}: {finding['kind']} ({instrument})"


_VALUE_CHAIN_NON_GOALS = [
    "Do not edit or loosen the consistency check (`value_chain_monitor.chain_violations`, "
    "`integrity_of`) to make the finding disappear; repair the reader that counts the wrong unit.",
    *_NON_GOALS[1:],
]


def issue_body(finding: Mapping[str, Any], instrument: str, generated_at: int) -> str:
    owner_choice = instrument == MODEL_CHANGE
    cid, kind = finding["capability_id"], finding["kind"]
    fmt = {"cid": cid, "kind": kind, "meaning": _FIRING_MEANING.get(kind, "")}
    stamp = _utc(generated_at).strftime("%Y-%m-%d %H:%MZ")
    lines = [
        marker(instrument, cid, kind),
        "",
        "## Why",
        "",
        _WHY[instrument].format(**fmt),
        "",
        f"Observer run: {stamp}. Detail from its artifact:",
        "",
        "```json",
        json.dumps(finding.get("detail") or {}, indent=1, sort_keys=True, default=str)[:1500],
        "```",
        "",
        "## Scope",
        "",
        (
            f"One decision: `{cid}`'s main model."
            if owner_choice
            else f"The first broken step behind `{cid}`'s `{kind}` finding, in this repository."
        ),
        "",
        "## Tasks",
        "",
        *[f"- [ ] {t.format(**fmt)}" for t in _TASKS[instrument]],
        "",
        "## Acceptance Criteria",
        "",
        *(
            ["- [ ] The decision and the comparison's numbers are recorded with `cite`."]
            if owner_choice
            else [
                "- [ ] The PR body names the first broken step and the evidence for it (numbers, query).",
                "- [ ] A test fails with the defect and passes with the fix (deliberate break, then "
                "revert).",
            ]
        ),
        f"- [ ] After deploy, the next `{instrument}` run no longer reports `{cid}` as `{kind}`; "
        "this issue then closes by itself (`src/instrument_findings.py`).",
        "",
        "## Non-Goals",
        "",
        *[f"- {n}" for n in (_VALUE_CHAIN_NON_GOALS if instrument == VALUE_CHAIN else _NON_GOALS)],
        "",
        "## Implementation Notes",
        "",
        "This issue is owned by `src/instrument_findings.py`: it closes when the observer stops "
        "reporting the finding and reopens if a later run reports it again. Link your PR to it "
        f"(`Closes #<this issue>`): the merged PR is how the `{instrument}` value-chain row counts "
        "this finding as acted on.",
    ]
    return "\n".join(lines)


# ----------------------------------------------------------------------------------------------
# GitHub
# ----------------------------------------------------------------------------------------------


def _default_gh(args: list[str]) -> tuple[bool, str, str]:
    from switch_review import _gh_call  # noqa: PLC0415 - the observer-aware gh runner

    return _gh_call(args, timeout_s=90)


def _ts(value: Any) -> int | None:
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def list_issues(gh: Gh) -> list[dict] | None:
    ok, out, _ = gh(
        [
            "api",
            f"repos/{REPO}/issues?labels={LABEL}&state=all&per_page=100",
            "--paginate",
            "--slurp",
        ]
    )
    if not ok:
        return None
    try:
        pages = json.loads(out or "[]")
    except ValueError:
        return None
    return [i for page in pages for i in (page or []) if "pull_request" not in i]


def merged_prs(gh: Gh, number: int, since: int) -> list[dict] | None:
    """Merged pull requests that reference issue `number` (timeline cross-references), merged at or
    after `since`. None when the read fails: unknown, never "no PR"."""
    ok, out, _ = gh(
        ["api", f"repos/{REPO}/issues/{number}/timeline?per_page=100", "--paginate", "--slurp"]
    )
    if not ok:
        return None
    try:
        pages = json.loads(out or "[]")
    except ValueError:
        return None
    found: dict[str, dict] = {}
    for event in (e for page in pages for e in (page or [])):
        if not isinstance(event, dict) or event.get("event") != "cross-referenced":
            continue
        src = (event.get("source") or {}).get("issue") or {}
        merged = _ts((src.get("pull_request") or {}).get("merged_at"))
        if merged is None or merged < since:
            continue
        repo = ((src.get("repository") or {}).get("full_name")) or REPO
        found[f"{repo}#{src.get('number')}"] = {
            "pr": f"{repo}#{src.get('number')}",
            "merged_at": merged,
        }
    return sorted(found.values(), key=lambda r: r["merged_at"])


def _ensure_labels(gh: Gh) -> None:
    for name, color in ((LABEL, "5319E7"), (PRIORITY_LABEL, "FBCA04")):
        ok, _, err = gh(["api", f"repos/{REPO}/labels/{name}"])
        if not ok and "404" in err:
            gh(
                [
                    "api",
                    "-X",
                    "POST",
                    f"repos/{REPO}/labels",
                    "-f",
                    f"name={name}",
                    "-f",
                    f"color={color}",
                ]
            )


# ----------------------------------------------------------------------------------------------
# The record
# ----------------------------------------------------------------------------------------------


def record_path(state_dir: Path | None = None) -> Path:
    return (state_dir or _state_dir()) / RECORD_NAME


def load_record(state_dir: Path | None = None) -> dict | None:
    """The record, an empty one when absent, None when unreadable (never a fresh empty record over
    a corrupt one: that would forget every act)."""
    path = record_path(state_dir)
    if not path.exists():
        return {"findings": {}, "runs": {}}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    data.setdefault("findings", {})
    data.setdefault("runs", {})
    return data


def _write_record(data: dict, state_dir: Path | None = None) -> None:
    path = record_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    tmp.replace(path)


def reconcile(
    instrument: str,
    *,
    gh: Gh | None = None,
    now: int | None = None,
    state_dir: Path | None = None,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    mirror_shape: Callable[[], str | None] | None = None,
) -> dict:
    now = int(time.time()) if now is None else now
    result: dict[str, Any] = {"instrument": instrument, "ts": now, "dry_run": dry_run}
    if not enabled(env):
        return {**result, "skipped": f"{KILL_SWITCH}=0"}
    refusal = None if dry_run else live_state_refusal(state_dir, env, mirror_shape)
    if refusal:
        return {**result, "skipped": refusal}
    read = read_findings(instrument, state_dir=state_dir, now=now)
    if "skipped" in read:
        return {**result, "skipped": read["skipped"]}
    if not dry_run:
        artifact_refusal = live_artifact_refusal(instrument, state_dir, env, mirror_shape)
        if artifact_refusal:
            return {**result, "skipped": artifact_refusal}
    record = load_record(state_dir)
    if record is None:
        return {**result, "skipped": f"{RECORD_NAME} unreadable; not overwritten"}
    gh = gh or _default_gh
    issues = list_issues(gh)
    if issues is None:
        return {**result, "skipped": "issue list unread"}
    by_marker: dict[str, list[dict]] = {}
    for listed in issues:
        body = listed.get("body") or ""
        start = body.find(MARKER_PREFIX)
        if start >= 0:
            end = body.find("-->", start)
            by_marker.setdefault(body[start : end + 3], []).append(listed)

    def issue_for(mark: str) -> dict | None:
        rows = by_marker.get(mark) or []
        return (
            sorted(rows, key=lambda i: (i.get("state") != "open", i["number"]))[0] if rows else None
        )

    findings = read["findings"]
    current = {key(instrument, f["capability_id"], f["kind"]): f for f in findings}
    counts = {"created": 0, "reopened": 0, "closed": 0, "left_not_planned": 0, "errors": 0}
    unread = read.get("unread_columns") or {}
    if findings and not dry_run:
        _ensure_labels(gh)
    for k, finding in sorted(current.items()):
        mark = marker(instrument, finding["capability_id"], finding["kind"])
        new_episode = k not in record["findings"]
        rec = record["findings"].setdefault(
            k,
            {
                "instrument": instrument,
                "capability_id": finding["capability_id"],
                "kind": finding["kind"],
                "first_seen": now,
                "issue": None,
                "opened_ts": None,
                "cleared_ts": None,
                "recurrences": 0,
                "merged_prs": [],
            },
        )
        if rec.get("cleared_ts") is not None:
            new_episode = True  # what the last one compared is settled
            rec["cleared_ts"] = None
            rec["recurrences"] = int(rec.get("recurrences") or 0) + 1
        rec["last_seen"] = read["generated_at"]
        issue = issue_for(mark)
        # Closing the issue settled what it compared (the hold's documented drain), so a finding that
        # reopens it starts from its own columns.
        settled = new_episode or (issue is not None and issue.get("state") != "open")
        if finding.get("columns"):
            # An earlier comparison this run could not repeat is still open: keep all its columns
            # beside the new ones until every one is read in the same run. A record that predates
            # `columns` stays without them until then, so any unread column still holds it.
            if settled or not held_by_unread(rec, unread):
                rec["columns"] = list(finding["columns"])
            elif rec.get("columns"):
                rec["columns"] = list(dict.fromkeys([*rec["columns"], *finding["columns"]]))
        if issue is None:
            if dry_run:
                counts["created"] += 1
                continue
            ok, out, _ = gh(
                [
                    "api",
                    "-X",
                    "POST",
                    f"repos/{REPO}/issues",
                    "-f",
                    f"title={issue_title(finding, instrument)}",
                    "-f",
                    f"body={issue_body(finding, instrument, read['generated_at'])}",
                    "-f",
                    f"labels[]={LABEL}",
                    "-f",
                    f"labels[]={PRIORITY_LABEL}",
                    *[a for x in EXTRA_LABELS.get(instrument, ()) for a in ("-f", f"labels[]={x}")],
                ]
            )
            if not ok:
                counts["errors"] += 1
                continue
            try:
                rec["issue"] = int(json.loads(out)["number"])
            except (ValueError, KeyError, TypeError):
                counts["errors"] += 1
                continue
            rec["opened_ts"] = now
            counts["created"] += 1
            continue
        rec["issue"] = int(issue["number"])
        rec["opened_ts"] = rec.get("opened_ts") or _ts(issue.get("created_at")) or now
        if issue.get("state") == "open":
            continue
        if issue.get("state_reason") == "not_planned":
            counts["left_not_planned"] += 1  # someone decided; reopening every run would loop
            continue
        if not dry_run:
            ok, _, _ = gh(
                ["api", "-X", "PATCH", f"repos/{REPO}/issues/{issue['number']}", "-f", "state=open"]
            )
            gh(
                [
                    "api",
                    "-X",
                    "POST",
                    f"repos/{REPO}/issues/{issue['number']}/comments",
                    "-f",
                    f"body=Reopened: the {instrument} run of "
                    f"{_utc(read['generated_at']):%Y-%m-%d %H:%MZ} still "
                    "reports this finding, so whatever closed this issue did not clear it.",
                ]
            )
            counts["errors"] += 0 if ok else 1
        counts["reopened"] += 1
    unmeasured = set(read.get("unmeasured_kinds") or [])
    held_unread = 0
    for k, rec in record["findings"].items():
        if rec.get("instrument") != instrument or k in current:
            continue
        if rec.get("kind") in unmeasured:
            continue  # its kind was not measured this run: unknown, never cleared
        issue = issue_for(marker(instrument, rec["capability_id"], rec["kind"]))
        # Older runs could record a clearance even though GitHub rejected the close.
        if rec.get("cleared_ts") is not None and (issue is None or issue.get("state") != "open"):
            continue
        if held_by_unread(rec, unread) and (issue is None or issue.get("state") == "open"):
            held_unread += 1
            continue
        if issue is None or issue.get("state") != "open":
            rec["cleared_ts"] = read["generated_at"]
            continue
        if not dry_run:
            ok, _, _ = gh(
                [
                    "api",
                    "-X",
                    "PATCH",
                    f"repos/{REPO}/issues/{issue['number']}",
                    "-f",
                    "state=closed",
                    "-f",
                    "state_reason=completed",
                ]
            )
            if not ok:
                rec["cleared_ts"] = None
                counts["errors"] += 1
                continue
            gh(
                [
                    "api",
                    "-X",
                    "POST",
                    f"repos/{REPO}/issues/{issue['number']}/comments",
                    "-f",
                    f"body=Cleared: the {instrument} run of "
                    f"{_utc(read['generated_at']):%Y-%m-%d %H:%MZ} no longer "
                    "reports this finding. Closed.",
                ]
            )
        rec["cleared_ts"] = read["generated_at"]
        counts["closed"] += 1
    # Acts: merged PRs referencing each issue that is open or cleared inside the window.
    since = now - WINDOW_DAYS * 86400
    for rec in record["findings"].values():
        if rec.get("instrument") != instrument or not rec.get("issue"):
            continue
        cleared = rec.get("cleared_ts")
        if cleared is not None and cleared < since:
            continue
        prs = merged_prs(gh, int(rec["issue"]), int(rec.get("opened_ts") or rec["first_seen"]))
        if prs is None:
            counts["errors"] += 1
            continue
        known = {p["pr"] for p in rec.get("merged_prs") or []}
        rec["merged_prs"] = list(rec.get("merged_prs") or []) + [
            p for p in prs if p["pr"] not in known
        ]
    open_issues = sum(
        1
        for r in record["findings"].values()
        if r.get("instrument") == instrument and r.get("cleared_ts") is None
    )
    run = {"ts": now, "artifact_ts": read["generated_at"], "findings": len(current), **counts}
    if held_unread:
        run["held_unread"] = held_unread
    record["runs"][instrument] = run
    if not dry_run:
        _write_record(record, state_dir)
    return {**result, **run, "open": open_issues}


# ----------------------------------------------------------------------------------------------
# The value chain the monitor reads (pure, from the record)
# ----------------------------------------------------------------------------------------------


def chain(record: Mapping[str, Any] | None, instrument: str, now: int) -> dict[str, int] | None:
    """acted_on / outcome / outcome_success / outcome_open / cleared_unattributed / findings for one
    observer over findings live in the window. None when the record is unread."""
    if record is None:
        return None
    since = now - WINDOW_DAYS * 86400
    out = dict.fromkeys(
        (
            "findings",
            "acted_on",
            "outcome",
            "outcome_success",
            "outcome_open",
            "cleared_unattributed",
        ),
        0,
    )
    for rec in (record.get("findings") or {}).values():
        if rec.get("instrument") != instrument:
            continue
        cleared = rec.get("cleared_ts")
        last = max(int(rec.get("last_seen") or 0), int(rec.get("first_seen") or 0))
        if (cleared is None and last < since) or (cleared is not None and cleared < since):
            continue
        out["findings"] += 1
        opened = int(rec.get("opened_ts") or rec.get("first_seen") or 0)
        acts = [p for p in rec.get("merged_prs") or [] if int(p.get("merged_at") or 0) >= opened]
        if not acts:
            out["cleared_unattributed"] += cleared is not None
            continue
        out["acted_on"] += 1
        first_act = min(int(p["merged_at"]) for p in acts)
        if cleared is not None and cleared >= first_act:
            out["outcome"] += 1
            out["outcome_success"] += 1  # cleared now; a recurrence reopens it (cleared_ts None)
        elif cleared is None:
            # Reported again after a merged act: open while it can still clear.
            out["outcome_open"] += 1
    return out


def status_lines(record: Mapping[str, Any] | None, now: int) -> list[str]:
    if record is None:
        return [f"instrument findings: {RECORD_NAME} unreadable"]
    lines = []
    for instrument in ARTIFACTS:
        c = chain(record, instrument, now)
        if c is None:  # unreachable: chain() is None only for an unread record, handled above
            continue
        run = (record.get("runs") or {}).get(instrument)
        last = (
            "never reconciled"
            if not run
            else (
                f"last reconcile {_utc(run['ts']):%Y-%m-%d %H:%MZ}: "
                f"findings {run['findings']}; created {run['created']}, reopened {run['reopened']}, "
                f"closed {run['closed']}"
            )
        )
        lines.append(
            f"{instrument}: {last}; in {WINDOW_DAYS} d: findings {c['findings']}, acted on "
            f"{c['acted_on']}, cleared after the act {c['outcome']}, open after the act "
            f"{c['outcome_open']}, cleared with no referencing PR {c['cleared_unattributed']}"
        )
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("reconcile")
    rec.add_argument("--instrument", required=True, choices=sorted(ARTIFACTS))
    rec.add_argument("--dry-run", action="store_true")
    stamp = sub.add_parser(
        "stamp-artifact",
        help="mark the observer JSON as produced by the deployed tick (orchestrate.sh only)",
    )
    stamp.add_argument("--instrument", required=True, choices=sorted(ARTIFACTS))
    sub.add_parser("status")
    args = parser.parse_args(argv)
    if args.cmd == "status":
        print("\n".join(status_lines(load_record(), int(time.time()))))
        return 0
    if args.cmd == "stamp-artifact":
        print(json.dumps(stamp_observer_artifact(args.instrument), sort_keys=True))
        return 0
    result = reconcile(args.instrument, dry_run=args.dry_run)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
