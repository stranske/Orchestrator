#!/usr/bin/env python3
"""Append-only authority for explicit provider rate-limit incidents."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import credential_redaction

HANDOFF = Path(os.environ.get("HANDOFF_DIR", Path.home() / ".codex" / "handoff"))
INCIDENT_FILE = HANDOFF / "rate-limit-incidents.ndjson"
LOCK_FILE = HANDOFF / "rate-limit-incidents.ndjson.lock"
SHED_DIR = HANDOFF / "capacity-shed"
SCHEMA = "rate-limit-incident/v1"
MAX_EVIDENCE_EXCERPT = 500
DEFAULT_COOLDOWN_S = 6 * 60 * 60
# A refusal with no stated reset (a spent budget) is retried by the next real job when the bench
# ends. Each earlier episode of the same agent and category inside this window doubles the bench;
# one quiet window drains the count and the bench returns to the default (stranske/Orchestrator#1418).
ESCALATION_WINDOW_S = 72 * 60 * 60
MAX_COOLDOWN_S = 72 * 60 * 60
MAX_DEDUP_SCAN_BYTES = 1024 * 1024
SHORT_EXIT_S = 120
# A refusal for SPEND with no stated reset (HTTP 402, `billing_exhausted`) holds the seat until a probe run succeeds
# (owner decision 2026-11-24, Orchestrator#1045). Before, the seat was benched 6-72 h and the next REAL job retried
# it: vibe's Mistral budget has been exhausted since 2026-11-11, and every lapse of the bench cost a failed job and
# a judge seat (23 incidents in 11-15..22). `probe_billing_holds` (run by capacity.py's hourly snapshot) sends one
# one-line request per BILLING_PROBE_INTERVAL_S and clears the hold when it is answered.
BILLING_HOLD = "billing_probe"
BILLING_PROBE_INTERVAL_S = 24 * 60 * 60
BILLING_PROBE_PROMPT = "Reply with the single word OK and nothing else."

# A model the account's transport refuses outright, e.g. codex on a ChatGPT subscription (2026-12-13):
#   "The 'gpt-6.3-astra' model is not supported when using Codex with a ChatGPT account."
# The model was registered active and auto-selectable on 2026-12-11, and the subscription catalog
# (`~/.codex/models_cache.json`) lists it `visibility: list` with the same access fields as the models
# that run, so only the refusal itself says it cannot run. It is `model_rejected`: never a shed (the seat
# is fine) and never agent incapability; the MODEL is held from automatic selection
# (`refused_models`, read by `adapters.automatic_profile_within_cap`) until a probe answers.
_SUBSCRIPTION_MODEL_REFUSAL = re.compile(
    r"\bThe '([A-Za-z0-9][A-Za-z0-9._:-]{0,80})' model is not supported when using "
    r"[A-Za-z]+ with an? [A-Za-z ]{1,40}? account\b"
)
# The refusal's drain, the billing hold's shape: one one-line probe per refused model per interval,
# run by capacity.py's hourly snapshot while the refusal stands. Answered => the refusal is removed.
MODEL_REFUSAL_PROBE_INTERVAL_S = 24 * 60 * 60


# Only codex can be probed for one model by argv here, so only codex refusals HOLD a model: a hold with
# no probe would have no drain. Another agent's `model_rejected` incident is recorded as before and
# holds nothing.
def production_codex_binary(model: str | None) -> str:
    """The CLI production dispatch runs `model` on (`adapters.profile_codex_binary`).

    A refusal is a property of a model ON A TRANSPORT, not of the model. On 2026-12-13 the PATH CLI
    (0.174.0) refused gpt-6.3-astra while the bundled CLI production uses for it (0.177.1) answered;
    a probe and a trial run on PATH `codex` held a working model out of automatic selection. So the
    probe asks the binary production would use, and the hold drains on that answer. Falls back to
    PATH `codex` only when resolution fails without an explicit pin."""
    import adapters  # noqa: PLC0415 - adapters imports this module; resolve at call time

    try:
        return str(adapters.profile_codex_binary(model))
    except RuntimeError:
        if adapters.CODEX_PROFILE_BIN_EXPLICIT:
            raise
        return "codex"


MODEL_REFUSAL_PROBE_ARGV = {
    "codex": lambda model, prompt: [
        production_codex_binary(model),
        "exec",
        "--json",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--model",
        model,
        prompt,
    ],
}

# codex `exec --json` events that mean the run DID something. An item whose own type is `error` is the
# harness's warning (every run prints "Under-development features enabled"), not work.
CODEX_WORK_EVENTS = frozenset({"item.started", "item.updated", "item.completed", "turn.completed"})


def _redact_bounded(text: str, max_len: int = MAX_EVIDENCE_EXCERPT) -> str:
    text = str(text or "")
    patterns = (
        r"sk-[A-Za-z0-9]{12,}",
        r"github_pat_[A-Za-z0-9_]{12,}",
        r"xox[baprs]-[A-Za-z0-9-]{10,}",
        r"Bearer\s+[^\s]+",
        r"(?:api[_-]?key|token|secret|password)\s*[=:]\s*[^\s,;]+",
        r"eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
    )
    for pattern in patterns:
        text = re.sub(pattern, "[REDACTED]", text, flags=re.IGNORECASE)
    # The shared shape list, after the six above: it holds what they lack, a GitHub token above all.
    # A run whose completion step died is classified from its unscrubbed log, and its excerpt lands
    # here.
    text = credential_redaction.redact(text)
    return text[:max_len] + ("...[TRUNCATED]" if len(text) > max_len else "")


def _hash_evidence(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()[:16]


def _has_provider_error_context(line: str) -> bool:
    """Require an error envelope, including Gemini's glog error prefix."""
    return bool(
        re.match(
            r"\s*(?:E\d{4}\s+\d{2}:\d{2}:\d{2}\.\d+\s+\d+\s+[^\]\n]+\]\s*)?"
            r"(?:agent\s+executor\s+error|provider\s+error|error|ActionRequiredError)\s*:",
            line,
            re.I,
        )
    )


def _contains_explicit_resource_exhausted(text: str) -> bool:
    """Recognize provider-shaped exhaustion, not implementation/review prose."""
    return bool(
        re.search(
            r"(?im)^\s*(?:\[resource_exhausted\]|resource_exhausted)\s*$"
            r"|^\s*(?:error|status|code|response|provider\s+error)\b[^\n]{0,120}"
            r"\bresource_exhausted\b"
            r'|^\s*\{[^\n]{0,120}"(?:status|code)"\s*:\s*"RESOURCE_EXHAUSTED"',
            text,
        )
    ) or any(
        _has_provider_error_context(line) and re.search(r"\bRESOURCE_EXHAUSTED\b", line, re.I)
        for line in text.splitlines()
    )


def _contains_billing_refusal(text: str) -> bool:
    """A provider refusing for SPEND (HTTP 402), in the harness's or the provider's own structure.

    On 2026-11-11 Mistral answered every vibe run with `status: 402 Payment Required` and
    `"type":"billing_vibe_budget_exhausted"` from at least 15:59Z. Nothing here recognized it, so no
    incident or shed was recorded, the seat stayed `ok`, and the closer kept dispatching repairs
    that died in six seconds (Workflows#4647, then #4637). Structure only, never prose: the
    provider's JSON error type, or a line-anchored `status: 402` field that the same text also names
    as a payment or budget refusal.
    """
    if re.search(r'(?i)"type"\s*:\s*"billing_[a-z0-9_]*(?:exhausted|exceeded)"', text):
        return True
    if _contains_out_of_credits_refusal(text):
        return True
    return bool(re.search(r"(?im)^\s*status(?:\s+code)?\s*[:=]\s*402\b", text)) and bool(
        re.search(r"(?i)\bpayment\s+required\b|\bbudget\s+exhausted\b", text)
    )


# Mistral's notice of 2026-12-04: from 2027-01-04 pay-as-you-go use is drawn from PREPAID credits, and a request
# made at a zero balance "returns an out of credits error until you add credits". Nothing resets that balance on
# its own, so it is a spend refusal like the 2026-11-11 402 and takes the same billing hold (a daily probe), not a
# timed bench. The exact wire shape was not published, so the reading stays structural, and the credit wording must
# sit INSIDE the envelope that reports the refusal: the provider's JSON error type; the `message` of the same flat
# `"object":"error"` body; the vibe CLI's `provider_message:` field inside its own `Error: API error from` block; or a
# 4xx `status:` field whose own line or following `reason:`/`provider_message:`/`message:` fields carry it. Task
# prose that quotes the phrase, or a status and the phrase from unrelated lines, is not a refusal.
# The patterns below are module constants (no input reaches a pattern) with bounded repeats.
_OUT_OF_CREDITS = (
    r"(?:out\s+of\s+credits?|insufficient\s+credits?|no\s+credits?\s+(?:left|remaining))"
)
_OUT_OF_CREDITS_TYPE = re.compile(
    r'(?i)"type"\s*:\s*"[a-z0-9_]{0,60}'
    r"(?:out_of_credits?|insufficient_credits?|credits?_(?:exhausted|depleted|insufficient))"
    r'[a-z0-9_]{0,60}"'
)
_FLAT_ERROR_OBJECT = re.compile(r'\{[^{}\n]{0,2000}"object"\s*:\s*"error"[^{}\n]{0,2000}\}', re.I)
_ERROR_OBJECT_CREDIT_MESSAGE = re.compile(
    rf'(?i)"message"\s*:\s*"[^"\n]{{0,200}}\b{_OUT_OF_CREDITS}\b'
)
_CLI_ERROR_BLOCK_CREDIT_MESSAGE = re.compile(
    r"(?im)^\s*Error:\s*API error from [^\n]{0,200}\n"
    r"(?:[ \t]+[a-z_]+\s*:[^\n]{0,400}\n){0,12}?"
    rf"[ \t]+provider_message\s*:[^\n]{{0,400}}\b{_OUT_OF_CREDITS}\b"
)
_STATUS_ENVELOPE_CREDIT = re.compile(
    r"(?im)^\s*status(?:\s+code)?\s*[:=]\s*4\d\d\b"
    rf"(?:[^\n]{{0,200}}\b{_OUT_OF_CREDITS}\b"
    r"|[^\n]{0,200}(?:\n[ \t]*[a-z_]+\s*:[^\n]{0,400}){0,6}?"
    rf"\n[ \t]*(?:reason|provider_message|message)\s*:[^\n]{{0,400}}\b{_OUT_OF_CREDITS}\b)"
)


def _contains_out_of_credits_refusal(text: str) -> bool:
    """A provider refusing because a prepaid credit balance is empty, in its own error envelope."""
    if _OUT_OF_CREDITS_TYPE.search(text):
        return True
    if any(
        _ERROR_OBJECT_CREDIT_MESSAGE.search(body.group(0))
        for body in _FLAT_ERROR_OBJECT.finditer(text)
    ):
        return True
    return bool(
        _CLI_ERROR_BLOCK_CREDIT_MESSAGE.search(text) or _STATUS_ENVELOPE_CREDIT.search(text)
    )


def _contains_model_rejection(text: str) -> bool:
    """Require HTTP 400 and the provider's JSON error message in the same envelope."""
    for match in re.finditer(
        r"(?im)^[ \t]*(?:(?:provider[ \t]+)?error:[ \t]*)?"
        r"(?:unexpected[ \t]+status|http(?:[ \t]+status)?|status(?:[ \t]+code)?)"
        r"[ \t]*[:=]?[ \t]*400(?:[ \t]+Bad[ \t]+Request)?[ \t]*:?[ \t]*"
        r"(?:\r?\n[ \t]*)?(?=\{)",
        text,
    ):
        try:
            body, _ = json.JSONDecoder().raw_decode(text[match.end() :].lstrip())
        except json.JSONDecodeError:
            continue
        error = body.get("error") if isinstance(body, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        if isinstance(message, str) and re.search(
            r"\bmodel(?:\s+[`'\"]?[\w./:-]+[`'\"]?)?\s+(?:is\s+)?"
            r"(?:not\s+supported|does\s+not\s+exist)\b"
            r"|\bunsupported\s+model\b|\binvalid\s+model\s+selection\b",
            message,
            re.I,
        ):
            return True
    return False


# The provider's own refusal, in every wording seen: codex "You've hit your usage limit", claude
# "You've hit your weekly limit · resets Dec 12 at 11pm (America/Chicago)" (and session/daily/model
# variants). Until 2026-12-11 only "usage" matched, so a claude refusal classified as unknown, set
# no hold, and the router kept sending claude work that failed in seconds: in the adjudicator trial
# of 2026-12-10, 70 of 70 claude failure logs were this refusal and each spent a case attempt.
CLAUDE_LIMIT_KINDS = r"(?:(?:usage|weekly|daily|session|5-hour|opus|sonnet|fable)\s+)?"
_BARE_LIMIT_REFUSAL = re.compile(
    r"\s*you(?:'|’)ve hit your " + CLAUDE_LIMIT_KINDS + r"limit\b[^\n]*\s*",
    re.I,
)


def is_bare_limit_refusal(text: str) -> bool:
    """Whether a run's whole output is the provider's limit refusal and nothing else.

    claude can exit 0 with that line as its entire output (MD#1264, 2026-06-27: a "PASS" whose whole
    output was "You've hit your weekly limit"). A successful run's stdout is otherwise never read as
    capacity evidence, because a summary may quote the phrase; a refusal that IS the output cannot be
    a summary of work."""
    return (
        isinstance(text, str) and bool(text.strip()) and bool(_BARE_LIMIT_REFUSAL.fullmatch(text))
    )


def classify_provider_failure(text: str) -> tuple[str, str, str]:
    """Return an authoritative category only for explicit provider refusal evidence."""
    if not isinstance(text, str) or not text:
        return "unknown", "non_authoritative", "none"
    if _contains_model_rejection(text):
        return "model_rejected", "http_400_model_rejected", "high"
    if _SUBSCRIPTION_MODEL_REFUSAL.search(text):
        return "model_rejected", "subscription_model_unsupported", "high"
    if re.search(
        r"(?:out of usage|usage exhausted|quota exhausted|capacity exhausted)"
        r"|(?:you(?:'|’)ve hit your " + CLAUDE_LIMIT_KINDS + r"limit)"
        r"|(?:credit(?:s| balance)? (?:exhausted|depleted|used up|too low))",
        text,
        re.I,
    ) or any(
        _has_provider_error_context(line)
        and re.search(r"\b(?:individual\s+)?quota\s+reached\b", line, re.I)
        for line in text.splitlines()
    ):
        return "quota", "quota_exhausted", "high"
    if _contains_billing_refusal(text):
        return "quota", "billing_exhausted", "high"
    if _contains_explicit_resource_exhausted(text):
        return "capacity", "resource_exhausted", "high"
    # A bare number is ordinary task prose (issue 429, 429 lines, 429 tests).
    # Require either the provider's standard phrase or an error/status/code
    # anchor immediately before the numeric status.
    if re.search(r"\btoo many requests\b", text, re.I) or re.search(
        r"\b(?:http(?:\s+status)?|status(?:\s+code)?|error(?:\s+code)?|response\s+code)"
        r"\s*[:=]?\s*429\b",
        text,
        re.I,
    ):
        return "rate_limit", "http_429", "high"
    # A generic mention of rate limits is common in successful task summaries and
    # implementation prompts. Require failure-shaped language before shedding.
    if re.search(
        r"(?:rate[ -]?limit(?:ed)?(?:\s+(?:was\s+))?(?:exceeded|exhausted|reached|hit))"
        r"|(?:(?:exceeded|exhausted|reached|hit)\s+(?:an?\s+)?(?:primary\s+|secondary\s+)?rate[ -]?limit)",
        text,
        re.I,
    ):
        return "rate_limit", "rate_limit_exhausted", "high"
    # ActionRequiredError is context, never capacity evidence by itself.
    return "unknown", "non_authoritative", "none"


def is_authoritative_error(text: str) -> bool:
    return classify_provider_failure(text)[2] == "high"


def parse_relay_reset_at(text: str, *, now: int | None = None) -> int | None:
    """Parse a provider's 'try again at' clock; naive times use host local time."""
    match = re.search(
        r"try again at\s+([A-Za-z]{3,9})\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+"
        r"(\d{4})\s+(\d{1,2}:\d{2})\s*(AM|PM)\b\s*(UTC|GMT|Z|[+-]\d{2}:?\d{2})?",
        text,
        re.I,
    )
    if not match:
        return None
    month, day, year, clock, meridiem, zone = match.groups()
    try:
        month_format = "%b" if len(month) == 3 else "%B"
        parsed = datetime.strptime(
            f"{month} {day} {year} {clock} {meridiem}",
            f"{month_format} %d %Y %I:%M %p",
        )
        if zone and zone.upper() in {"UTC", "GMT", "Z"}:
            parsed = parsed.replace(tzinfo=timezone.utc)
        elif zone:
            normalized = zone if ":" in zone else zone[:3] + ":" + zone[3:]
            parsed = datetime.fromisoformat(parsed.isoformat() + normalized)
        reset_at = int(parsed.timestamp())
    except (ValueError, OverflowError, OSError):  # a date the platform clock cannot hold
        return None
    return reset_at if reset_at > int(now or time.time()) else None


def generate_relay_decision_id(
    *, when: datetime | None = None, pid: int | None = None, random_hex: str | None = None
) -> str:
    """Coordinator token shape for one pacing decision: ``<utc>-<pid>-<random>``.

    Compact UTC (no ``:``) keeps the token a single log field. The importer and
    ``record-lane-round --relay-decision-id`` accept any nonempty no-whitespace
    token up to ``feedback.RELAY_DECISION_ID_MAX_CHARS`` (176 after the
    ``relay-pacing:id:`` run-id prefix); this helper is the documented production
    form. Prefer the ``generate-relay-decision-id`` CLI so the relay does not need
    ``$ORCH`` on ``PYTHONPATH``.
    """
    stamp = (when or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    token = random_hex if random_hex is not None else secrets.token_hex(4)
    if not token or any(char.isspace() for char in token) or len(token) > 32:
        raise ValueError("random_hex must be a nonempty token of at most 32 characters")
    return f"{stamp}-{pid if pid is not None else os.getpid()}-{token}"


_RELAY_PACING_AGENTS = frozenset({"codex", "claude", "claude_code", "cursor", "muse"})


def _relay_weight_token(value: Any) -> str:
    """Compact numeric weight for the pacing log, or unknown when unmeasured."""
    if value is None or isinstance(value, bool):
        return "unknown"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "unknown"
    if number != number or number in (float("inf"), float("-inf")):  # NaN / inf
        return "unknown"
    if number == int(number):
        return str(int(number))
    return f"{number:g}"


def _relay_candidate_weight(row: Mapping[str, Any]) -> str:
    """Prefer measured routing_weight; absent measurement logs neutral 1.

    Matches ``router._pacing_choice`` (unmetered seats compete at weight 1.0).
    Legacy Cursor receipts used to emit ``cursor:unknown`` when ``pacing`` was
    absent, which failed the #891 weights half of the Oct 27 pass even after
    pick-agent started printing ``log_fields``.
    """
    if "routing_weight" in row and row.get("routing_weight") is not None:
        return _relay_weight_token(row.get("routing_weight"))
    pace = row.get("pacing")
    if isinstance(pace, Mapping) and pace.get("routing_weight") is not None:
        return _relay_weight_token(pace.get("routing_weight"))
    return "1"


def _relay_candidate_state(row: Mapping[str, Any]) -> str:
    state = row.get("state")
    if isinstance(state, str) and state.strip():
        return state.strip()
    pace = row.get("pacing")
    if isinstance(pace, Mapping):
        nested = pace.get("state")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    return "unknown"


def relay_log_fields_from_decision(
    decision: Mapping[str, Any], *, candidates: str
) -> dict[str, str]:
    """Importer-valid ``weights`` / ``states`` tokens from pick-agent decision JSON.

    Host ``handoff-relay.sh`` must not re-derive weights from nested ``pacing`` alone:
    issue #891's neutral Cursor receipt puts ``routing_weight`` 1.0 on the candidate
    while ``pacing`` stays absent — a nested-only path logs ``cursor:unknown`` and the
    weekly pass never sees numeric consumption (owner 2026-10-23). Candidate order
    follows the relay's candidates list.
    """
    names = [part for part in candidates.split(",") if part]
    if not names or not set(names) <= _RELAY_PACING_AGENTS:
        raise ValueError("candidates must be a nonempty list of supported agents")
    by_agent: dict[str, Mapping[str, Any]] = {}
    raw = decision.get("candidates")
    if isinstance(raw, list):
        for row in raw:
            if not isinstance(row, Mapping):
                continue
            agent = row.get("agent")
            if isinstance(agent, str) and agent in _RELAY_PACING_AGENTS:
                by_agent[agent] = row
    weights = []
    states = []
    for name in names:
        row = by_agent.get(name, {"agent": name})
        weights.append(f"{name}:{_relay_candidate_weight(row)}")
        states.append(f"{name}:{_relay_candidate_state(row)}")
    policy = decision.get("policy")
    return {
        "weights": ",".join(weights),
        "states": ",".join(states),
        "policy": policy if isinstance(policy, str) and policy.strip() else "unmeasured",
    }


def append_relay_pacing_decision(
    *,
    source: str,
    lane: str,
    candidates: str,
    chosen: str,
    weights: str,
    states: str,
    fallback: str,
    decision_id: str | None = None,
    log: Path | None = None,
    when: datetime | None = None,
) -> str:
    """Append one importer-valid pacing line with a decision_id; return that id.

    Call at relay decision time so ``relay-pacing.log`` and the later
    ``record-lane-round --relay-decision-id`` share one token without hand-formatting
    the log line. Omitting ``decision_id`` generates the documented
    ``<utc>-<pid>-<random>`` shape.
    """
    import feedback

    if source not in _RELAY_PACING_AGENTS:
        raise ValueError("source must be a supported relay agent")
    if lane not in {"opener", "closer"}:
        raise ValueError("lane must be opener or closer")
    if fallback not in {"yes", "no"}:
        raise ValueError("fallback must be yes or no")
    cand_list = [part for part in candidates.split(",") if part]
    if not cand_list or chosen not in cand_list or not set(cand_list) <= _RELAY_PACING_AGENTS:
        raise ValueError("candidates must include chosen and only supported agents")
    for label, value in (
        ("weights", weights),
        ("states", states),
        ("candidates", candidates),
        ("chosen", chosen),
    ):
        if not value or any(char.isspace() for char in value):
            raise ValueError(f"{label} must be a nonempty no-whitespace token")
    token = decision_id if decision_id is not None else generate_relay_decision_id(when=when)
    if (
        not token
        or len(token) > feedback.RELAY_DECISION_ID_MAX_CHARS
        or any(char.isspace() for char in token)
    ):
        raise ValueError(
            "decision_id must be a nonempty token of at most "
            f"{feedback.RELAY_DECISION_ID_MAX_CHARS} characters"
        )
    stamp = (
        (when or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    line = (
        f"{stamp} decision_id={token} source={source} lane={lane} "
        f"candidates={candidates} chosen={chosen} weights={weights} "
        f"states={states} fallback={fallback}\n"
    )
    path = (
        log
        if log is not None
        else Path(os.environ.get("HANDOFF_PACING_LOG", str(HANDOFF / "relay-pacing.log")))
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
    return token


def record_lane_round(
    *,
    agent: str,
    surface: str = "handoff-relay",
    lane: str,
    receiver_reason: str | None,
    exit_status: int,
    output_file: Path,
    ts: int | None = None,
    relay_decision_id: str | None = None,
) -> dict[str, Any]:
    """Persist every relay exit and shed only on a nonzero authoritative failure."""
    import feedback

    if agent not in {"codex", "claude", "cursor", "muse"}:
        raise ValueError("agent must be codex, claude, cursor or muse")
    if not surface.strip():
        raise ValueError("surface must be nonempty")
    if not output_file.is_file() or output_file.stat().st_size > 128 * 1024:
        raise ValueError("output-file must be a readable tail of at most 128 KiB")
    evidence = "\n".join(output_file.read_text(errors="replace").splitlines()[-40:])
    timestamp = int(ts or time.time())
    category, subcategory, confidence = classify_provider_failure(evidence)
    authoritative = exit_status != 0 and confidence == "high"
    error_class = subcategory if authoritative else ("none" if exit_status == 0 else "unknown")
    decision_id = feedback.record_lane_round(
        agent,
        lane,
        receiver_reason,
        exit_status,
        error_class,
        timestamp,
        relay_decision_id=relay_decision_id,
    )
    # The installed relay already invokes this exit hook. Mirror sync activates the join
    # without editing a host-owned launcher. Telemetry failure must not hide a provider incident.
    try:
        pacing = feedback.ingest_relay_pacing(
            Path(os.environ.get("HANDOFF_PACING_LOG", HANDOFF / "relay-pacing.log")), now=timestamp
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        pacing = {"status": "unavailable", "reason": str(exc)}
    incident = None
    if authoritative:
        incident = record_incident(
            agent=agent,
            surface=surface,
            category=category,
            run_id=decision_id,
            evidence=evidence,
            timestamp=timestamp,
            reset_at=parse_relay_reset_at(evidence, now=timestamp),
            extra={"subcategory": subcategory, "lane": lane},
        )
    return {
        "decision_id": decision_id,
        "relay_pacing": pacing,
        "error_class": error_class,
        "incident_id": incident.get("incident_id") if incident else None,
        "shed": bool(incident and incident.get("shed")),
    }


def stdout_carries_capacity_evidence(text: str) -> bool:
    """Whether successful stdout is explicit enough to include in failure classification."""
    if not isinstance(text, str) or not text:
        return False
    return (
        _contains_explicit_resource_exhausted(text)
        or _contains_billing_refusal(text)
        or is_bare_limit_refusal(text)
        or bool(
            re.search(r"(?im)^\s*ActionRequiredError\b[^\n]*(?:out of usage|quota exhausted)", text)
        )
    )


def json_event(line: str) -> dict | None:
    """The JSON object this log line holds, or None for any other line."""
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        event = json.loads(text)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None


def is_codex_work_event(event: dict) -> bool:
    """A codex `exec --json` event that means the run DID something: the agent's own record of what
    it ran, read and said. An `error` item is the harness talking, not the agent working."""
    kind = event.get("type")
    if kind not in CODEX_WORK_EVENTS:
        return False
    item = event.get("item")
    return kind == "turn.completed" or not (isinstance(item, dict) and item.get("type") == "error")


def codex_agent_messages(lines: list[str]) -> list[str]:
    """What the agent SAID in a codex `exec --json` stream: the text of each completed
    `agent_message` item, in order. Everything else in the stream is what it ran and read, which can
    quote anything, or the harness talking. Empty when the agent said nothing.

    The one shape codex prints: 733 of 733 agent messages in the codex offload logs on 2026-10-05
    were an `item.completed` whose item is `{"type": "agent_message", "text": ...}`, none of them
    empty."""
    messages = []
    for line in lines:
        event = json_event(line) or {}
        item = event.get("item")
        if event.get("type") != "item.completed" or not isinstance(item, dict):
            continue
        text = item.get("text")
        if item.get("type") == "agent_message" and isinstance(text, str) and text.strip():
            messages.append(text)
    return messages


def failure_evidence(lines: list[str]) -> list[str]:
    """A failed run's output without the agent's own record of its work.

    A failed run's output is read as error evidence, but a codex `exec --json` transcript is also
    every command the agent ran and every file it read: a run that `sed`s a doc about quotas carries
    "quota exhausted" in an `item.completed` event. On 2026-10-04, 11 of the 64 codex dispatch
    transcripts did, with no refusal anywhere, and two codex offloads (2026-09-19, 09-20) that had
    printed such a doc were recorded as quota incidents, each shedding the seat. Codex's own failure
    evidence is its harness events (`turn.failed`, `error`) and its stderr lines, which stay. A
    text-only log has no such structure and stays whole.

    One predicate for every reader of a failed run: the completion reconciler's log segment
    (`ledger_reconcile`) and a synchronous run's stdout (`failed_stdout_evidence`). Both observers of
    a run share one incident (`_idempotency_key`), so a rule only one of them applied would let the
    other record the incident the first had refused.
    """
    return [line for line in lines if not is_codex_work_event(json_event(line) or {})]


def failed_stdout_evidence(agent: str, stdout: str) -> str:
    """The part of a FAILED synchronous run's stdout that may be read as provider evidence.

    codex prints its `exec --json` stream on stdout in every mode but `assess`, so its stdout is read
    less the agent's own work events (`failure_evidence`). Every other agent's stdout is its final
    text, which has no such structure, and is read whole by design. A successful run's stdout is not
    this function's to read: it counts only through `stdout_carries_capacity_evidence`.
    """
    if agent != "codex":
        return stdout
    return "\n".join(failure_evidence(stdout.splitlines()))


def _harness_error_messages(event: dict) -> list[str]:
    """The text of one codex harness error event (`error`, `turn.failed`, or an error item)."""
    kind = event.get("type")
    if kind == "error":
        holder: object = event
    elif kind == "turn.failed":
        holder = event.get("error")
    else:
        holder = event.get("item")
        if not (isinstance(holder, dict) and holder.get("type") == "error"):
            return []
    if isinstance(holder, str):
        return [holder]
    message = holder.get("message") if isinstance(holder, dict) else None
    return [message] if isinstance(message, str) else []


_RESETS_IN = re.compile(
    r"Resets\s+in\s+((?:\d+d)?(?:\d+h)?(?:\d+m)?(?:\d+(?:\.\d+)?s)?)(?!\w)", re.I
)
_DURATION_UNITS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def parse_resets_in_duration(text: str, *, now: int | None = None) -> int | None:
    """Parse provider copy like ``Resets in 140h5m6s`` into an absolute unix time.

    agy prints a Go ``time.Duration``, which drops leading zero units: ``Resets in 45m0s`` and
    ``Resets in 30s`` under an hour. Until 2026-11-12 only the full ``NhNmNs`` form matched, so a
    gemini refusal due inside the hour fell back to DEFAULT_COOLDOWN_S. A day unit is accepted too.
    """
    match = _RESETS_IN.search(text)
    if not match or not match.group(1):
        return None
    parts = re.findall(r"(\d+(?:\.\d+)?)([dhms])", match.group(1).lower())
    if not parts:
        return None
    seconds = sum(float(value) * _DURATION_UNITS[unit] for value, unit in parts)
    base = now if now is not None else int(time.time())
    return base + int(math.ceil(seconds))


_USAGE_WINDOW_RESET = re.compile(
    r"usage\s+window\s+resets\s+at\s+"
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2}))",
    re.I,
)


def parse_usage_window_reset_at(text: str, *, now: int | None = None) -> int | None:
    """Parse muse's ``Your usage window resets at 2026-11-16T00:00:00Z`` into a unix time.

    Only a reset still in the future counts; a stale stated time is no reason to hold the seat.
    """
    match = _USAGE_WINDOW_RESET.search(text)
    if not match:
        return None
    stamp = match.group(1)
    if stamp.endswith(("Z", "z")):
        stamp = stamp[:-1] + "+00:00"
    try:
        reset_at = int(datetime.fromisoformat(stamp).timestamp())
    except ValueError:
        return None
    return reset_at if reset_at > int(now if now is not None else time.time()) else None


_CLAUDE_RESET = re.compile(
    r"resets\s+(?:(?P<month>[A-Za-z]{3,9})\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>am|pm)\s*"
    r"\((?P<zone>[A-Za-z_]+(?:/[A-Za-z0-9_+-]+)*)\)",
    re.I,
)


def parse_claude_reset_at(text: str, *, now: int | None = None) -> int | None:
    """Parse claude's ``resets Dec 12 at 11pm (America/Chicago)`` or ``resets 12am (UTC)``.

    The zone is the provider's own, named in parentheses; without one the clock is ambiguous and
    the answer is None (the default cooldown). A clock with no date is its next occurrence after
    `now`; a date with no year rolls over only when it is more than 180 days past. Only a
    reset still in the future counts."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError  # noqa: PLC0415

    match = _CLAUDE_RESET.search(text or "")
    if not match:
        return None
    try:
        zone = ZoneInfo(match["zone"])
    except (ZoneInfoNotFoundError, ValueError):
        return None
    hour = int(match["hour"]) % 12 + (12 if match["meridiem"].lower() == "pm" else 0)
    minute = int(match["minute"] or 0)
    base = int(now if now is not None else time.time())
    local_now = datetime.fromtimestamp(base, zone)
    try:
        if match["month"]:
            month_format = "%b" if len(match["month"]) == 3 else "%B"
            month = datetime.strptime(match["month"][:9], month_format).month
            candidate = local_now.replace(
                month=month,
                day=int(match["day"]),
                hour=hour,
                minute=minute,
                second=0,
                microsecond=0,
            )
            if candidate.timestamp() <= base and base - candidate.timestamp() > 180 * 86400:
                candidate = candidate.replace(year=candidate.year + 1)
        else:
            candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate.timestamp() <= base:
                candidate = datetime.fromtimestamp(candidate.timestamp() + 86400, zone).replace(
                    hour=hour, minute=minute
                )
    except ValueError:  # a day the month does not have, or a month name strptime refuses
        return None
    reset_at = int(candidate.timestamp())
    return reset_at if reset_at > base else None


def provider_reset_at(agent: str, lines: list[str], *, now: int | None = None) -> int | None:
    """When the provider says it will serve again, or None for the default cooldown.

    Codex: the reset is the provider's clock ("try again at Sep 28th, 2026 8:26 PM"), and it may
    come only from the provider's text: the messages of the harness's `error` and `turn.failed`
    events among the lines `failure_evidence` keeps. A plain line is never read for codex. A codex
    run without `--json` (`assess`) prints its transcript as text, and stderr can carry the agent's
    commands too, so a plain line may be the agent's own work, and a reset read from it would hold
    the seat until whatever date that work happened to mention.

    Gemini: output is plain text (glog-prefixed agent-executor lines). Parse ``Resets in <Go
    duration>`` from those lines so shed lasts until the provider's stated window rather than
    DEFAULT_COOLDOWN_S.

    Muse: the run's terminal failure states an ISO time ("Subscription quota exhausted. Your usage
    window resets at 2026-11-16T00:00:00Z."), read only from a line that is itself an authoritative
    provider refusal. Before 2026-11-12 muse fell to the 6 h cooldown, so a weekly exhaustion
    re-admitted the seat every 6 h to fail again (trip-planner#2029 repair, 07:03Z).

    Claude: the refusal line itself states the reset and its zone ("You've hit your weekly limit ·
    resets Dec 12 at 11pm (America/Chicago)"), read only from a line that is an authoritative
    refusal, so a reset an agent merely wrote about never holds the seat.
    Every other agent's answer is None, and the seat sheds for the cooldown.

    One reading for every observer of a run: the synchronous offload, `adapters.dispatch` and the
    completion reconciler. They share one incident (`_idempotency_key`), and the first to record it
    sets the shed, so a reading only one of them made would decide by which one ran first. Until
    2026-10-05 the offload passed no reset at all: the two codex refusals of 2026-09-25
    (offload:codex:1790322148167312000 and 1790322306091352000) named Sep 28 and shed for the 6 h
    cooldown. Several stated resets in one run: the latest is the one that binds.
    """
    if agent == "gemini":
        resets = []
        for line in failure_evidence(lines):
            if not _has_provider_error_context(line) or not is_authoritative_error(line):
                continue
            reset = parse_resets_in_duration(line, now=now)
            if reset is not None:
                resets.append(reset)
        return max(resets) if resets else None
    if agent == "muse":
        resets = []
        for line in failure_evidence(lines):
            if not is_authoritative_error(line):
                continue
            reset = parse_usage_window_reset_at(line, now=now)
            if reset is not None:
                resets.append(reset)
        return max(resets) if resets else None
    if agent == "claude":
        resets = []
        for line in lines:
            if not is_authoritative_error(line):
                continue
            reset = parse_claude_reset_at(line, now=now)
            if reset is not None:
                resets.append(reset)
        return max(resets) if resets else None
    if agent != "codex":
        return None
    resets = []
    for line in failure_evidence(lines):
        for message in _harness_error_messages(json_event(line) or {}):
            reset = parse_relay_reset_at(message, now=now)
            if reset is not None:
                resets.append(reset)
    return max(resets) if resets else None


def get_structured_evidence(
    error_text: str, agent: str, surface: str, run_id: str | None = None, target: str | None = None
) -> dict[str, Any]:
    category, subcategory, confidence = classify_provider_failure(error_text)
    return {
        "agent": agent,
        "surface": surface,
        "run_id": run_id,
        "target": target,
        "category": category,
        "subcategory": subcategory,
        "confidence": confidence,
        "is_authoritative": confidence == "high",
        "should_shed": confidence == "high" and category != "model_rejected",
        "evidence_excerpt": _redact_bounded(error_text),
        "evidence_hash": _hash_evidence(error_text),
    }


def _ensure_paths() -> None:
    HANDOFF.mkdir(parents=True, exist_ok=True)
    SHED_DIR.mkdir(parents=True, exist_ok=True)
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)


def _acquire_lock(blocking: bool = True) -> int:
    import fcntl

    _ensure_paths()
    fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
    flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        fcntl.flock(fd, flags)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _release_lock(fd: int) -> None:
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def incident_lock(blocking: bool = True) -> Iterator[int]:
    """Hold the shared incident/shed fcntl lock with guaranteed descriptor cleanup."""
    fd = _acquire_lock(blocking=blocking)
    try:
        yield fd
    finally:
        _release_lock(fd)


def _idempotency_key(run_id: str, agent: str, category: str, surface: str) -> str:
    del surface
    # The same failed run can be observed by both the synchronous dispatcher and
    # the completion reconciler. It is one incident, regardless of observer.
    return f"{run_id}|{agent}|{category}"


def _recent_rows() -> list[dict[str, Any]]:
    """The ledger's rows within its bounded suffix, oldest first; unreadable rows are skipped."""
    if not INCIDENT_FILE.exists():
        return []
    try:
        with INCIDENT_FILE.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            start = max(0, size - MAX_DEDUP_SCAN_BYTES)
            handle.seek(start)
            if start:
                handle.readline()  # Drop the first partial row from the bounded suffix.
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _existing_incident_context(
    key: str,
) -> tuple[dict[str, Any] | None, set[str], set[str]]:
    parsed_rows = _recent_rows()
    match_index: int | None = None
    for index, row in enumerate(parsed_rows):
        if row.get("idempotency_key") == key:
            match_index = index
    if match_index is None:
        return None, set(), set()
    matched = dict(parsed_rows[match_index])
    earlier_ids = {str(r["incident_id"]) for r in parsed_rows[:match_index] if r.get("incident_id")}
    later_rows = parsed_rows[match_index + 1 :]
    later_ids = {str(r["incident_id"]) for r in later_rows if r.get("incident_id")}
    if any(
        r.get("agent") == matched.get("agent") and _is_incident_recovered(r) for r in later_rows
    ):
        matched["recovered"] = True
    return matched, earlier_ids, later_ids


def _existing_idempotency_key(key: str) -> str | None:
    matched, _, _ = _existing_incident_context(key)
    return matched.get("incident_id") if matched else None


def _cooldown_seconds(
    category: str,
    agent: str | None = None,
    timestamp: int | None = None,
    incident_id: str | None = None,
) -> int | None:
    """The bench for one incident: the base doubled per earlier episode, capped at MAX_COOLDOWN_S.

    Episodes are this agent's ledger rows in the same category from ESCALATION_WINDOW_S before
    `timestamp` up to it, the incident itself (`incident_id`) excluded. A row less than one base
    bench after the last counted one is the same exhaustion seen by another in-flight run, not a
    re-entry: on the live ledger most same-agent incidents arrive under an hour apart, and counting
    each would bench a seat for the cap on its first burst. No agent: the base alone.
    """
    if category not in {"rate_limit", "quota", "capacity"}:
        return None
    try:
        base = max(0, int(os.environ.get("ORCH_PROVIDER_COOLDOWN_S", str(DEFAULT_COOLDOWN_S))))
    except ValueError:
        base = DEFAULT_COOLDOWN_S
    if agent is None:
        return base
    now = int(timestamp if timestamp is not None else time.time())
    stamps = []
    for row in _recent_rows():
        if row.get("agent") != agent or row.get("category") != category:
            continue
        if incident_id is not None and row.get("incident_id") == incident_id:
            continue
        try:
            ts = int(row["ts"])
        except (KeyError, TypeError, ValueError):
            continue
        if now - ESCALATION_WINDOW_S <= ts <= now:
            stamps.append(ts)
    episodes, last = 0, None
    for ts in sorted(stamps):
        if last is None or ts - last >= base:
            episodes, last = episodes + 1, ts
    if last is None or now - last >= base:
        episodes += 1  # this incident opens a new episode
    return min(base * 2 ** min(episodes - 1, 32), MAX_COOLDOWN_S)


# All Gemini models draw ONE provider quota (checked 2026-11-15T22:44Z, agy 1.5.9,
# `agy -p "/usage" --output-format json`): group "Gemini Models" lists Gemini 4 Carbon, Argon,
# Hydrogen, the Orchestrator variants and Gemini 3.8 Flash under one `gemini-weekly` and one
# `gemini-5h` bucket; the only other group is "Claude and GPT models". So a gemini quota incident
# sheds the whole seat: cheap/mid dispatches would go into the same exhausted pool and fail
# (stranske/Orchestrator#1387). The earlier premise, that Argon and Flash were separate quotas,
# came from 2026-11-07, when one Argon incident shed gemini for a week while Flash still answered.
# Model families that DO have their own quota group, as `/usage` reports it. A quota incident on
# one of them sheds only gemini's `full` tier. Empty while the pool is shared: a future split is
# this one edit, and the tier-scope machinery in ensure_shed/capacity stays in place for it.
GEMINI_SEPARATE_QUOTA_FAMILIES: tuple[str, ...] = ()
_INIT_MODEL = re.compile(r'"init"\s*:\s*\{[^{}]*?"model"\s*:\s*"([A-Za-z0-9._:-]+)"')


def failed_model(agent: str, evidence: str) -> str | None:
    """The model a failed run asked for: gemini's from agy's own `init` event, any agent's from a
    subscription refusal that names it; None when absent."""
    if not evidence:
        return None
    refused = _SUBSCRIPTION_MODEL_REFUSAL.findall(evidence)
    if refused:
        return refused[-1]
    if agent != "gemini":
        return None
    found = _INIT_MODEL.findall(evidence)
    return found[-1] if found else None


def recorded_run_model(agent: str, run_id: str | None) -> str | None:
    """The model the feedback DB recorded for a gemini run; None when unknown.

    A quota refusal can arrive before agy prints its `init` event, so the evidence never names the
    model (2026-11-09, Workflows#4515: `dispatch gemini/full`, refused at once). The run row was
    written at dispatch and names what was asked for (`agy:gemini-4-argon-high`). If it is wrong,
    the next refusal carries its own `init` model and widens the shed, never narrows it.
    """
    if agent != "gemini" or not run_id:
        return None
    try:
        import feedback

        uri = Path(feedback.DB_PATH).resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=2) as conn:
            row = conn.execute(
                "SELECT model FROM runs WHERE run_id=? ORDER BY ts DESC LIMIT 1", (run_id,)
            ).fetchone()
    except Exception:
        return None
    model = str(row[0] or "") if row else ""
    return model.split(":", 1)[-1] or None


_MODEL_TOKEN = re.compile(r"[^a-z0-9]+")


def _model_tokens(text: str) -> set[str]:
    return {token for token in _MODEL_TOKEN.split(text.lower()) if token}


def tier_scope_for(agent: str, model: str | None) -> str | None:
    """`full` only when the failed gemini model's family has its own quota group
    (GEMINI_SEPARATE_QUOTA_FAMILIES); otherwise None, which sheds the whole seat.

    One policy for writing a marker and for honouring one already on disk (capacity.shed_marker).
    A family matches on whole name tokens, case-insensitively ("Argon" or "gemini 4 argon" match
    `gemini-4-argon-high`); a blank entry matches nothing, so a typo cannot scope every model.
    """
    if agent != "gemini" or not model:
        return None
    tokens = _model_tokens(model)
    for family in GEMINI_SEPARATE_QUOTA_FAMILIES:
        wanted = _model_tokens(family)
        if wanted and wanted <= tokens:
            return "full"
    return None


def ensure_shed(
    agent: str,
    *,
    category: str,
    incident_id: str,
    expires_at: int | None = None,
    reset_at: int | None = None,
    model: str | None = None,
    tier_scope: str | None = None,
    hold: str | None = None,
    created_at: int | None = None,
) -> bool:
    """Write or extend one JSON marker without shortening or narrowing an active shed.

    `hold=BILLING_HOLD` writes a marker with no expiry that `probe_billing_holds` clears. It supersedes a timed
    cooldown, leaves an existing hold (and its probe schedule) as it is, and never replaces a manual marker.

    A whole-seat marker (no `tier_scope`) is never narrowed to one tier while it is active; a
    tier-scoped marker is widened to the whole seat when a whole-seat incident arrives.

    `created_at` is when the provider refused, for a marker restored from an older incident. Recovery needs
    evidence newer than it, so dating a restored marker "now" discards every reading taken since the refusal.
    """
    if category == "model_rejected":
        return False  # A rejected model says nothing about the seat's remaining capacity.
    _ensure_paths()
    marker = SHED_DIR / agent
    temporary: Path | None = None
    with incident_lock():
        try:
            if marker.exists():
                try:
                    existing = json.loads(marker.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    # Legacy empty or malformed markers remain manual, authoritative sheds.
                    return True
                if hold is not None:
                    if isinstance(existing, dict) and existing.get("hold") == hold:
                        return True  # already held; its probe schedule stands
                    expiry = existing.get("expires_at") if isinstance(existing, dict) else None
                    if (
                        isinstance(expiry, bool)
                        or not isinstance(expiry, (int, float))
                        or not math.isfinite(expiry)
                    ):
                        return True  # a manual marker is the owner's; leave it
                    # otherwise a hold supersedes the timed cooldown: write it below
                else:
                    existing_expiry = (
                        existing.get("expires_at") if isinstance(existing, dict) else None
                    )
                    if (
                        isinstance(existing_expiry, bool)
                        or not isinstance(existing_expiry, (int, float))
                        or not math.isfinite(existing_expiry)
                    ):
                        return True
                    existing_scope = (
                        existing.get("tier_scope") if isinstance(existing, dict) else None
                    )
                    if existing_expiry > time.time():
                        if existing_scope is None and tier_scope is not None:
                            return True  # an active whole-seat shed is never narrowed
                        widening = existing_scope is not None and tier_scope is None
                        if not widening and (expires_at is None or expires_at <= existing_expiry):
                            return True
                        if widening and (expires_at is None or expires_at < existing_expiry):
                            expires_at = int(existing_expiry)
            payload = {
                "created_at": int(time.time()) if created_at is None else created_at,
                "category": category,
                "incident_id": incident_id,
            }
            if expires_at is not None:
                payload["expires_at"] = expires_at
            if reset_at is not None:
                payload["reset_at"] = reset_at
            if model is not None:
                payload["model"] = model
            if tier_scope is not None:
                payload["tier_scope"] = tier_scope
            if hold is not None:
                payload["hold"] = hold
                payload["probe_after"] = int(time.time()) + BILLING_PROBE_INTERVAL_S
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=SHED_DIR, prefix=f".{agent}.", delete=False
                ) as handle:
                    temporary = Path(handle.name)
                    handle.write(json.dumps(payload, sort_keys=True) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, marker)
                temporary = None
                return True
            except OSError:
                return False
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


_RECOVERED_STATUSES = frozenset({"recovered", "cleared", "resolved"})


def _is_recovered_fields(
    *,
    status: str | None = None,
    next_success_at: int | None = None,
    extra: Mapping[str, Any] | None = None,
) -> bool:
    if next_success_at is not None:
        return True
    if isinstance(status, str) and status.strip().lower() in _RECOVERED_STATUSES:
        return True
    if isinstance(extra, Mapping) and bool(extra.get("recovered") or extra.get("cleared")):
        return True
    return False


def _is_incident_recovered(row: Mapping[str, Any]) -> bool:
    if bool(row.get("recovered") or row.get("cleared")):
        return True
    if row.get("recovered_at") is not None or row.get("cleared_at") is not None:
        return True
    extra = row.get("extra") if isinstance(row.get("extra"), Mapping) else None
    return _is_recovered_fields(
        status=row.get("status") if isinstance(row.get("status"), str) else None,
        next_success_at=row.get("next_success_at"),
        extra=extra,
    )


def _mark_incident_recovered_locked(
    *,
    agent: str,
    incident_id: str | None = None,
    cleared_at: int | None = None,
    next_success_at: int | None = None,
) -> None:
    if not INCIDENT_FILE.exists() or not INCIDENT_FILE.is_file():
        return
    try:
        lines = INCIDENT_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        updated = False
        new_lines: list[str] = []
        stamp = int(cleared_at if cleared_at is not None else time.time())
        for line in lines:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                new_lines.append(line)
                continue
            if not isinstance(row, dict):
                new_lines.append(line)
                continue
            matches = (
                row.get("incident_id") == incident_id
                if incident_id is not None
                else row.get("agent") == agent
            )
            if matches and not _is_incident_recovered(row):
                row["recovered"] = True
                row["cleared_at"] = stamp
                if next_success_at is not None:
                    row["next_success_at"] = next_success_at
                new_lines.append(json.dumps(row, sort_keys=True, separators=(",", ":")))
                updated = True
            else:
                new_lines.append(line)
        if updated:
            INCIDENT_FILE.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    except OSError:
        return


def _inspect_existing_hold(
    agent: str,
    existing_row: Mapping[str, Any],
    *,
    orig_expires_at: int,
    now: int,
    earlier_incident_ids: set[str],
    later_incident_ids: set[str],
) -> str:
    """Return 'none', 'own_active', or 'newer_or_manual'."""
    marker = SHED_DIR / agent
    if not marker.exists():
        return "none"
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "newer_or_manual"
    if not isinstance(payload, dict):
        return "newer_or_manual"
    marker_expiry = payload.get("expires_at")
    if (
        isinstance(marker_expiry, bool)
        or not isinstance(marker_expiry, (int, float))
        or not math.isfinite(marker_expiry)
    ):
        return "newer_or_manual"
    if marker_expiry <= now:
        return "none"
    existing_id = existing_row.get("incident_id")
    marker_incident_id = payload.get("incident_id")
    if not isinstance(marker_incident_id, str) or not marker_incident_id:
        return "newer_or_manual"
    if marker_incident_id in later_incident_ids:
        return "newer_or_manual"
    if marker_incident_id != existing_id and marker_incident_id not in earlier_incident_ids:
        return "newer_or_manual"
    marker_scope = payload.get("tier_scope")
    row_scope = existing_row.get("tier_scope")
    widening = marker_scope is not None and row_scope is None
    if not widening and marker_expiry >= orig_expires_at:
        return "own_active" if marker_incident_id == existing_id else "newer_or_manual"
    return "none"


def _marker_is_manual(agent: str) -> bool:
    """True when the seat's marker is the owner's: unreadable, not a dict, or neither timed nor a hold."""
    marker = SHED_DIR / agent
    if not marker.exists():
        return False
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True
    if not isinstance(payload, dict):
        return True
    if payload.get("hold") == BILLING_HOLD:
        return False
    expiry = payload.get("expires_at")
    return (
        isinstance(expiry, bool)
        or not isinstance(expiry, (int, float))
        or not math.isfinite(expiry)
    )


def _incident_time(row: Mapping[str, Any], now: int) -> int:
    """When the ledger row says the provider refused; `now` when it does not say or says the future."""
    ts = row.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
        return now
    return min(int(ts), now)


def _repair_dedup_incident(
    *,
    existing_id: str,
    existing_row: Mapping[str, Any] | None,
    earlier_incident_ids: set[str],
    later_incident_ids: set[str],
    agent: str,
    category: str,
    now: int,
    recovered: bool,
) -> dict[str, Any]:
    if existing_row is None:
        return {"status": "ok", "deduped": True, "incident_id": existing_id, "shed": False}
    row_category = str(existing_row.get("category") or category)
    row_shed_requested = (
        bool(existing_row.get("shed_requested")) and row_category != "model_rejected"
    )
    if not row_shed_requested or recovered or _is_incident_recovered(existing_row):
        return {"status": "ok", "deduped": True, "incident_id": existing_id, "shed": False}
    row_extra = existing_row.get("extra")
    if (
        existing_row.get("expires_at") is None
        and existing_row.get("reset_at") is None
        and isinstance(row_extra, Mapping)
        and row_extra.get("subcategory") == "billing_exhausted"
    ):
        # A billing hold persisted with no expiry; a failed first publication is repaired here, not dropped.
        if _marker_is_manual(agent):
            return {"status": "ok", "deduped": True, "incident_id": existing_id, "shed": False}
        shed_created = ensure_shed(
            agent,
            category=row_category,
            incident_id=existing_id,
            model=existing_row.get("model"),
            tier_scope=existing_row.get("tier_scope"),
            hold=BILLING_HOLD,
        )
        return {
            "status": "ok" if shed_created else "shed_unfulfilled",
            "deduped": True,
            "incident_id": existing_id,
            "shed": shed_created,
        }
    row_expires_at = existing_row.get("expires_at")
    if (
        isinstance(row_expires_at, bool)
        or not isinstance(row_expires_at, (int, float))
        or not math.isfinite(row_expires_at)
    ):
        return {"status": "ok", "deduped": True, "incident_id": existing_id, "shed": False}
    orig_expires_at = int(row_expires_at)
    if now >= orig_expires_at:
        return {"status": "ok", "deduped": True, "incident_id": existing_id, "shed": False}
    hold_state = _inspect_existing_hold(
        agent,
        existing_row,
        orig_expires_at=orig_expires_at,
        now=now,
        earlier_incident_ids=earlier_incident_ids,
        later_incident_ids=later_incident_ids,
    )
    if hold_state == "own_active":
        return {"status": "ok", "deduped": True, "incident_id": existing_id, "shed": True}
    if hold_state == "newer_or_manual":
        return {"status": "ok", "deduped": True, "incident_id": existing_id, "shed": False}
    shed_created = ensure_shed(
        agent,
        category=row_category,
        incident_id=existing_id,
        expires_at=orig_expires_at,
        created_at=_incident_time(existing_row, now),
        reset_at=existing_row.get("reset_at"),
        model=existing_row.get("model"),
        tier_scope=existing_row.get("tier_scope"),
    )
    return {
        "status": "ok" if shed_created else "shed_unfulfilled",
        "deduped": True,
        "incident_id": existing_id,
        "shed": shed_created,
    }


def record_incident(
    *,
    agent: str,
    surface: str,
    category: str,
    status: str = "observed",
    provider: str | None = None,
    target: str | None = None,
    run_id: str | None = None,
    evidence: str = "",
    timestamp: int | None = None,
    shed: bool = True,
    credential_pool: str | None = None,
    resource: str | None = None,
    reset_at: int | None = None,
    reroute: str | None = None,
    next_success_at: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append exactly one incident line while holding an exclusive fcntl lock."""
    if not agent or not surface or not category:
        raise ValueError("agent, surface, and category are required")
    now = int(timestamp if timestamp is not None else time.time())
    timestamp = now
    stable_run_id = run_id or f"sync:{_hash_evidence(str(target) + evidence)}"
    key = _idempotency_key(stable_run_id, agent, category, surface)
    incident_id = _hash_evidence(key)
    model = failed_model(agent, evidence) or recorded_run_model(agent, run_id)
    tier_scope = tier_scope_for(agent, model) if category in ("quota", "rate_limit") else None
    shed_requested = bool(shed) and category != "model_rejected"
    billing_hold = (
        shed_requested
        and reset_at is None
        and isinstance(extra, dict)
        and extra.get("subcategory") == "billing_exhausted"
    )
    recovered = _is_recovered_fields(status=status, next_success_at=next_success_at, extra=extra)
    record: dict[str, Any] = {
        "schema": SCHEMA,
        "incident_id": incident_id,
        "idempotency_key": key,
        "ts": timestamp,
        "run_id": stable_run_id,
        "agent": agent,
        "provider": provider or agent,
        "surface": surface,
        "category": category,
        "status": status,
        "target": target,
        "shed_requested": shed_requested,
        "model": model,
        "tier_scope": tier_scope,
        "recovered": recovered,
        "evidence_hash": _hash_evidence(evidence),
        "evidence_excerpt": _redact_bounded(evidence),
    }
    record.update(
        {
            key: value
            for key, value in {
                "credential_pool": credential_pool,
                "resource": resource,
                "reset_at": reset_at,
                "reroute": reroute,
                "next_success_at": next_success_at,
            }.items()
            if value is not None
        }
    )
    if extra:
        record["extra"] = {key: value for key, value in extra.items() if value is not None}
    existing: str | None = None
    existing_row: dict[str, Any] | None = None
    earlier_incident_ids: set[str] = set()
    later_incident_ids: set[str] = set()
    expires_at: int | None = None
    with incident_lock():
        existing_row, earlier_incident_ids, later_incident_ids = _existing_incident_context(key)
        existing = existing_row.get("incident_id") if existing_row else None
        if existing:
            if recovered and existing_row is not None and not _is_incident_recovered(existing_row):
                _mark_incident_recovered_locked(
                    agent=agent,
                    incident_id=existing,
                    cleared_at=now,
                    next_success_at=next_success_at,
                )
                existing_row = {**existing_row, "recovered": True}
        else:
            # Persist the escalated expiry before publication so dedup repair restores it exactly.
            cooldown = _cooldown_seconds(category, agent, timestamp, incident_id)
            expires_at = timestamp + cooldown if cooldown is not None else None
            if billing_hold:
                expires_at = None  # held until a probe run succeeds, not for a fixed bench
            if reset_at is not None and expires_at is not None:
                expires_at = max(expires_at, reset_at)
            record["expires_at"] = expires_at
            if recovered:
                _mark_incident_recovered_locked(
                    agent=agent,
                    cleared_at=now,
                    next_success_at=next_success_at,
                )
            line = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode(
                "utf-8"
            )
            ledger_fd = os.open(INCIDENT_FILE, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            with os.fdopen(ledger_fd, "wb") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
    if existing:
        return _repair_dedup_incident(
            existing_id=existing,
            existing_row=existing_row,
            earlier_incident_ids=earlier_incident_ids,
            later_incident_ids=later_incident_ids,
            agent=agent,
            category=category,
            now=now,
            recovered=recovered,
        )
    if (
        category == "model_rejected"
        and model
        and not recovered
        and agent in MODEL_REFUSAL_PROBE_ARGV
    ):
        record_model_refusal(agent, model, incident_id=incident_id, now=now)
    shed_created = (
        ensure_shed(
            agent,
            category=category,
            incident_id=incident_id,
            expires_at=expires_at,
            reset_at=reset_at,
            model=model,
            tier_scope=tier_scope,
            hold=BILLING_HOLD if billing_hold else None,
        )
        if shed_requested and not recovered
        else False
    )
    return {
        "status": (
            "shed_unfulfilled" if (shed_requested and not recovered and not shed_created) else "ok"
        ),
        "deduped": False,
        "incident_id": incident_id,
        "shed": shed_created,
    }


# None => beside the shed markers (HANDOFF/model-refusals); tests/conftest.py points it at tmp.
MODEL_REFUSAL_DIR: Path | None = None


def _model_refusal_dir() -> Path:
    return (
        MODEL_REFUSAL_DIR if MODEL_REFUSAL_DIR is not None else SHED_DIR.parent / "model-refusals"
    )


def _model_refusal_path(agent: str) -> Path:
    return _model_refusal_dir() / f"{agent}.json"


def refused_models(agent: str) -> dict[str, dict[str, Any]]:
    """`{model: {incident_id, refused_at, probe_after}}` the agent's transport refused and no probe has
    since answered. Unreadable or absent means none: a refusal can only hold a model while its record
    exists, and the probe that removes it runs while it stands (`probe_model_refusals`)."""
    try:
        payload = json.loads(_model_refusal_path(agent).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {str(m): dict(v) for m, v in payload.items() if isinstance(v, dict) and m}


def _write_model_refusals(agent: str, refusals: dict[str, dict[str, Any]]) -> bool:
    path = _model_refusal_path(agent)
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not refusals:
            path.unlink(missing_ok=True)
            return True
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{agent}.", delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(json.dumps(refusals, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
        return True
    except OSError:
        return False
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def record_model_refusal(
    agent: str, model: str, *, incident_id: str | None = None, now: float | None = None
) -> bool:
    """Hold `model` from automatic selection for `agent`; a standing refusal keeps its first date.
    Refused (False) for an agent with no probe: that hold could never drain."""
    if agent not in MODEL_REFUSAL_PROBE_ARGV:
        return False
    clock = int(time.time() if now is None else now)
    with incident_lock():
        refusals = refused_models(agent)
        entry = refusals.get(model) or {"refused_at": clock}
        entry.update(
            {
                "incident_id": incident_id or entry.get("incident_id"),
                "probe_after": clock + MODEL_REFUSAL_PROBE_INTERVAL_S,
                "last_refused_at": clock,
            }
        )
        refusals[model] = entry
        return _write_model_refusals(agent, refusals)


def model_refusal_counts(*, now: float | None = None) -> dict[str, int]:
    """The gate's two numbers, printed together: models held (blocking) and probes due now
    (drainable). `refused N, probe due M` with M 0 for longer than the interval is a stuck probe."""
    clock = time.time() if now is None else now
    blocking = drainable = 0
    for agent in _refusal_agents():
        for entry in refused_models(agent).values():
            blocking += 1
            due = entry.get("probe_after")
            if not isinstance(due, (int, float)) or isinstance(due, bool) or due <= clock:
                drainable += 1
    return {"refused_models": blocking, "probe_due": drainable}


def _refusal_agents() -> list[str]:
    try:
        return sorted(
            p.stem
            for p in _model_refusal_dir().iterdir()
            if p.suffix == ".json" and not p.name.startswith(".")
        )
    except OSError:
        return []


def _run_model_probe(agent: str, model: str) -> tuple[bool, str]:
    build = MODEL_REFUSAL_PROBE_ARGV.get(agent)
    if build is None:
        return False, "unprobeable"
    workdir = Path(tempfile.mkdtemp(prefix="model-refusal-probe-"))
    try:
        proc = subprocess.run(
            build(model, BILLING_PROBE_PROMPT),
            capture_output=True,
            text=True,
            timeout=180,
            stdin=subprocess.DEVNULL,
            cwd=workdir,
        )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    text = (
        "\n".join(failure_evidence((proc.stdout or "").splitlines())) + "\n" + (proc.stderr or "")
    )
    answered = proc.returncode == 0 and not _SUBSCRIPTION_MODEL_REFUSAL.search(text)
    return answered, text


def probe_model_refusals(
    *, now: float | None = None, run: Callable[[str, str], tuple[bool, str]] | None = None
) -> list[dict[str, Any]]:
    """Probe each refused model once its `probe_after` has passed; remove the refusal when it answers.

    The drain of `refused_models`, and it runs while the refusal stands: it is a direct one-line
    request to that model, not a routed job, so the refusal cannot block it. A probe refused again
    (or that cannot run) moves `probe_after` on by the interval. Never raises."""
    clock = time.time() if now is None else now
    probe = run or _run_model_probe
    results: list[dict[str, Any]] = []
    for agent in _refusal_agents():
        for model, entry in sorted(refused_models(agent).items()):
            due = entry.get("probe_after")
            if isinstance(due, (int, float)) and not isinstance(due, bool) and due > clock:
                results.append({"agent": agent, "model": model, "probe": "not_due"})
                continue
            try:
                answered, text = probe(agent, model)
            except Exception as exc:  # noqa: BLE001
                answered, text = False, f"{type(exc).__name__}: {exc}"
            with incident_lock():
                refusals = refused_models(agent)
                if model not in refusals:
                    results.append({"agent": agent, "model": model, "probe": "already_cleared"})
                    continue
                if answered:
                    refusals.pop(model)
                    outcome = "cleared"
                else:
                    refusals[model]["probe_after"] = int(clock) + MODEL_REFUSAL_PROBE_INTERVAL_S
                    outcome = "unprobeable" if text == "unprobeable" else "still_refused"
                written = _write_model_refusals(agent, refusals)
            row = {"agent": agent, "model": model, "probe": outcome if written else "write_failed"}
            if not answered:
                row["evidence"] = _redact_bounded(text)[:200]
            results.append(row)
    return results


def check_shed(agent: str) -> bool:
    return (SHED_DIR / agent).exists()


def _allow_shed_kw(offload) -> dict:
    """`{"allow_shed": True}` when `offload` takes it (an injected test double may not)."""
    import inspect  # noqa: PLC0415

    try:
        params = inspect.signature(offload).parameters
    except (TypeError, ValueError):
        return {}
    takes = "allow_shed" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    return {"allow_shed": True} if takes else {}


def probe_billing_holds(*, now: float | None = None, offload=None) -> list[dict]:
    """Probe each seat held for a billing refusal once its `probe_after` has passed; clear it when answered.

    One one-line request per held seat per BILLING_PROBE_INTERVAL_S. A probe that is refused again (or cannot run)
    moves `probe_after` on by the interval, so a held seat costs one tiny request a day and never a real job.
    Never raises; returns one row per seat it looked at."""
    now = time.time() if now is None else now
    results: list[dict] = []
    try:
        markers = sorted(
            p for p in SHED_DIR.iterdir() if p.is_file() and not p.name.startswith(".")
        )
    except OSError:
        return results
    for marker in markers:
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get("hold") != BILLING_HOLD:
            continue
        agent, due = marker.name, payload.get("probe_after")
        if isinstance(due, (int, float)) and not isinstance(due, bool) and due > now:
            results.append({"agent": agent, "probe": "not_due", "probe_after": int(due)})
            continue
        try:
            if offload is None:
                import dispatcher  # noqa: PLC0415

                offload = dispatcher.offload
            seat: dict[str, Any] = {}
            if agent == "claude":
                import adapters  # noqa: PLC0415

                # an explicit mode turns off offload's automatic claude backup: the held seat must answer itself
                seat["mode"] = adapters.DEFAULT_OFFLOAD_TIER
            out = (
                offload(
                    agent,
                    BILLING_PROBE_PROMPT,
                    timeout=180,
                    task_type="review",
                    subject_id=f"billing-probe:{agent}",
                    **seat,
                    # The probe IS the drain of the hold: it must reach the held seat (2026-11-29,
                    # offload now refuses shed seats unless the caller says it clears the hold).
                    **_allow_shed_kw(offload),
                )
                or {}
            )
            text = f"{out.get('output') or ''}\n{out.get('error') or ''}"
            answered_by = out.get("agent", agent)
            answered = (
                out.get("exit") == 0
                and answered_by == agent
                and not _contains_billing_refusal(text)
            )
            if out.get("exit") == 0 and answered_by != agent:
                text = f"answered by substitute {answered_by}, not the held seat"
        except Exception as exc:  # noqa: BLE001
            answered, text = False, f"{type(exc).__name__}: {exc}"
        probed_id = payload.get("incident_id")
        if answered:
            cleared = _clear_hold_if_unchanged(agent, probed_id)
            results.append({"agent": agent, "probe": "cleared" if cleared else "marker_changed"})
            continue
        rescheduled = _reschedule_hold(agent, probed_id, int(now) + BILLING_PROBE_INTERVAL_S)
        results.append(
            {
                "agent": agent,
                "probe": "still_refused" if rescheduled else "reschedule_failed",
                "evidence": _redact_bounded(text)[:200],
            }
        )
    return results


def _held_marker_locked(agent: str, incident_id: Any) -> dict | None:
    """Under incident_lock: the marker's payload if it is still the billing hold that was probed, else None."""
    try:
        current = json.loads((SHED_DIR / agent).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        isinstance(current, dict)
        and current.get("hold") == BILLING_HOLD
        and current.get("incident_id") == incident_id
    ):
        return current
    return None


def _clear_hold_if_unchanged(agent: str, incident_id: Any) -> bool:
    """Clear the hold only if the marker is still the one probed; a replacement (e.g. manual) stays."""
    with incident_lock():
        if _held_marker_locked(agent, incident_id) is None:
            return False
        _mark_incident_recovered_locked(agent=agent)
        try:
            (SHED_DIR / agent).unlink()
        except FileNotFoundError:
            return False
        return True


def _reschedule_hold(agent: str, incident_id: Any, probe_after: int) -> bool:
    """Move the probed hold's `probe_after` by atomic replacement; on failure the previous marker stands."""
    temporary: Path | None = None
    with incident_lock():
        current = _held_marker_locked(agent, incident_id)
        if current is None:
            return False
        current["probe_after"] = probe_after
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=SHED_DIR, prefix=f".{agent}.", delete=False
            ) as handle:
                temporary = Path(handle.name)
                handle.write(json.dumps(current, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, SHED_DIR / agent)
            temporary = None
            return True
        except OSError:
            return False
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def clear_shed(agent: str) -> bool:
    with incident_lock():
        _mark_incident_recovered_locked(agent=agent)
    try:
        (SHED_DIR / agent).unlink()
        return True
    except FileNotFoundError:
        return False


def _selftest() -> int:
    global HANDOFF, INCIDENT_FILE, LOCK_FILE, SHED_DIR
    old = HANDOFF, INCIDENT_FILE, LOCK_FILE, SHED_DIR
    tmp = Path(tempfile.mkdtemp(prefix="rate-incidents-selftest-"))
    try:
        HANDOFF, INCIDENT_FILE = tmp, tmp / "incidents.ndjson"
        LOCK_FILE, SHED_DIR = tmp / "incidents.lock", tmp / "shed"
        assert not is_authoritative_error("ActionRequiredError")
        assert not is_authoritative_error("implemented rate limit handling")
        assert is_authoritative_error("ActionRequiredError: out of usage")
        assert is_authoritative_error("resource_exhausted") and is_authoritative_error("HTTP 429")
        stream = [
            '{"type":"item.completed","item":{"type":"command_execution",'
            '"aggregated_output":"OFFLOAD_INCOMPLETE: quoted by a doc"}}',
            '{"type":"item.completed","item":{"type":"agent_message","text":"Report staged."}}',
            '{"type":"item.completed","item":{"type":"agent_message","text":"  "}}',
            "not an event",
        ]
        assert codex_agent_messages(stream) == ["Report staged."]
        assert codex_agent_messages(["not an event"]) == []
        INCIDENT_FILE.write_text('{"prior":true}\n')
        first = record_incident(
            agent="codex",
            surface="selftest",
            category="quota",
            run_id="r1",
            evidence="quota exhausted",
        )
        assert len(INCIDENT_FILE.read_text().splitlines()) == 2
        assert record_incident(
            agent="codex",
            surface="selftest",
            category="quota",
            run_id="r1",
            evidence="quota exhausted",
        )["deduped"]
        assert first["incident_id"]
        # Claude: its own refusal line is quota evidence, and its stated reset (with zone) binds.
        claude_refusal = "You've hit your weekly limit · resets Dec 12 at 11pm (America/Chicago)"
        assert classify_provider_failure(claude_refusal)[0] == "quota"
        assert provider_reset_at("claude", [claude_refusal], now=1797030000) == 1797138000
        assert provider_reset_at("claude", ["resets Dec 12 at 11pm (America/Chicago)"]) is None
        # Codex: reset from harness error events only, never a plain line.
        refusal = "You've hit your usage limit. Try again at Jan 5th, 2099 3:11 AM."
        event = json.dumps({"type": "turn.failed", "error": {"message": refusal}})
        assert provider_reset_at("codex", [event]) == parse_relay_reset_at(refusal) is not None
        assert provider_reset_at("codex", [refusal]) is None
        assert provider_reset_at("claude", [event]) is None
        # Gemini: glog agent-executor Individual quota line is authoritative quota + Resets-in.
        gemini_line = (
            "E1018 01:42:33.766065 697 errorreport.go:224] agent executor error: generating and "
            "executing: RESOURCE_EXHAUSTED (code 429): Individual quota reached. Please upgrade "
            "your subscription to increase your limits. Resets in 140h5m6s."
        )
        assert classify_provider_failure(gemini_line) == ("quota", "quota_exhausted", "high")
        assert not is_authoritative_error("handle RESOURCE_EXHAUSTED errors")
        for prose in ("handle RESOURCE_EXHAUSTED (code 429) errors", "handle quota reached errors"):
            assert not is_authoritative_error(prose)
            assert not stdout_carries_capacity_evidence(prose)
        base = 1_700_000_000
        assert (
            provider_reset_at("gemini", [gemini_line], now=base) == base + 140 * 3600 + 5 * 60 + 6
        )
        assert provider_reset_at(
            "gemini", ["Document Resets in 999h0m0s", gemini_line], now=base
        ) == provider_reset_at("gemini", [gemini_line], now=base)
        print("rate_incidents.py selftest: OK")
        return 0
    finally:
        HANDOFF, INCIDENT_FILE, LOCK_FILE, SHED_DIR = old
        shutil.rmtree(tmp, ignore_errors=True)


def _load_rows() -> list[dict[str, Any]]:
    if not INCIDENT_FILE.exists():
        return []
    rows = []
    for line in INCIDENT_FILE.read_text(errors="replace").splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _short_failed_marker(run_id: str) -> tuple[int, int, int] | None:
    if not run_id or Path(run_id).name != run_id:
        return None
    path = HANDOFF / "dispatch-logs" / "done" / f"{run_id}.json"
    try:
        # The dispatcher appends time.time_ns(); the shell marker records whole seconds.
        started = int(run_id.rpartition("-")[2]) // 1_000_000_000
        marker = json.loads(path.read_text())
        if not isinstance(marker, dict) or marker.get("run_id") != run_id:
            return None
        ended = int(marker["ts"])
        rc = int(marker["rc"])
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        return None
    elapsed = ended - started
    if rc != 0 and 0 <= elapsed <= SHORT_EXIT_S:
        return ended, rc, elapsed
    return None


def short_exit_evidence_pending(run_id: str, *, now: float) -> bool:
    """Check whether a short failed dispatch is still in the incident ledger grace period."""
    marker = _short_failed_marker(run_id)
    return marker is not None and now - marker[0] < SHORT_EXIT_S


def run_never_ran(run_id: str, *, now: float | None = None, ledger_only: bool = False) -> str:
    """Return refusal evidence, or classify a short failed dispatch after the ledger grace period.

    When ``ledger_only`` is true (PR head advanced), only confirmed incident-ledger rows count —
    a short exit marker alone must not suppress productive scoring.
    """
    if not run_id or Path(run_id).name != run_id:
        return ""
    try:
        rows = _load_rows()
    except OSError as exc:
        print(
            f"rate_incidents: unable to read incident ledger (errno={exc.errno})", file=sys.stderr
        )
        rows = []
    for row in reversed(rows):
        if row.get("run_id") == run_id:
            return f"provider incident: {row.get('category') or 'refusal'}"

    if ledger_only:
        return ""

    marker = _short_failed_marker(run_id)
    if marker is None:
        return ""
    ended, rc, elapsed = marker
    now = time.time() if now is None else now
    if now - ended >= SHORT_EXIT_S:
        return f"agent exited {rc} after {elapsed}s"
    return ""


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selftest", action="store_true")
    subparsers = parser.add_subparsers(dest="command")
    classify_parser = subparsers.add_parser(
        "classify", help="classify evidence from --evidence or stdin"
    )
    classify_parser.add_argument("--evidence")
    record_parser = subparsers.add_parser("record", help="append one authoritative incident")
    record_parser.add_argument("--agent", required=True)
    record_parser.add_argument("--provider")
    record_parser.add_argument("--surface", required=True)
    record_parser.add_argument("--target")
    record_parser.add_argument("--run-id")
    record_parser.add_argument("--credential-pool")
    record_parser.add_argument("--resource")
    record_parser.add_argument("--reset-at", type=int)
    record_parser.add_argument("--reroute")
    record_parser.add_argument("--next-success-at", type=int)
    record_parser.add_argument(
        "--category", choices=("auto", "rate_limit", "quota", "capacity"), default="auto"
    )
    record_parser.add_argument("--status", default="observed")
    record_parser.add_argument("--evidence")
    record_parser.add_argument("--no-shed", action="store_true")
    lane_parser = subparsers.add_parser(
        "record-lane-round", help="record a detached handoff relay round"
    )
    lane_parser.add_argument(
        "--agent", choices=("codex", "claude", "cursor", "muse"), required=True
    )
    lane_parser.add_argument("--surface", required=True)
    lane_parser.add_argument("--lane", choices=("opener", "closer"), required=True)
    lane_parser.add_argument("--receiver-reason")
    lane_parser.add_argument("--exit", dest="exit_status", type=int, required=True)
    lane_parser.add_argument("--output-file", type=Path, required=True)
    lane_parser.add_argument("--ts", type=int)
    lane_parser.add_argument("--relay-decision-id")
    subparsers.add_parser(
        "generate-relay-decision-id",
        help="print one <utc>-<pid>-<random> token for the relay pacing log",
    )
    append_parser = subparsers.add_parser(
        "append-relay-pacing-decision",
        help="append one decision_id= pacing log line; print the token",
    )
    append_parser.add_argument("--source", required=True)
    append_parser.add_argument("--lane", choices=("opener", "closer"), required=True)
    append_parser.add_argument("--candidates", required=True)
    append_parser.add_argument("--chosen", required=True)
    append_parser.add_argument("--weights", required=True)
    append_parser.add_argument("--states", required=True)
    append_parser.add_argument("--fallback", choices=("yes", "no"), required=True)
    append_parser.add_argument("--decision-id")
    append_parser.add_argument("--log", type=Path)
    append_parser.add_argument("--ts", type=int, help="UTC epoch second for the log stamp")
    format_parser = subparsers.add_parser(
        "format-relay-pacing-fields",
        help="turn pick-agent decision JSON (stdin) into weights=/states= log tokens",
    )
    format_parser.add_argument("--candidates", required=True)
    subparsers.add_parser("summary", help="summarize the append-only incident ledger")
    args = parser.parse_args(argv)
    if args.selftest:
        return _selftest()
    if args.command == "generate-relay-decision-id":
        print(generate_relay_decision_id())
        return 0
    if args.command == "format-relay-pacing-fields":
        try:
            payload = json.loads(sys.stdin.read())
            if not isinstance(payload, dict):
                raise ValueError("decision JSON must be an object")
            print(json.dumps(relay_log_fields_from_decision(payload, candidates=args.candidates)))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            parser.error(str(exc))
        return 0
    if args.command == "append-relay-pacing-decision":
        try:
            when = datetime.fromtimestamp(args.ts, timezone.utc) if args.ts is not None else None
            token = append_relay_pacing_decision(
                source=args.source,
                lane=args.lane,
                candidates=args.candidates,
                chosen=args.chosen,
                weights=args.weights,
                states=args.states,
                fallback=args.fallback,
                decision_id=args.decision_id,
                log=args.log,
                when=when,
            )
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(token)
        return 0
    if args.command == "classify":
        evidence = args.evidence if args.evidence is not None else sys.stdin.read()
        print(json.dumps(get_structured_evidence(evidence, "unknown", "cli"), sort_keys=True))
        return 0
    if args.command == "record":
        evidence = args.evidence if args.evidence is not None else sys.stdin.read()
        category, subcategory, confidence = classify_provider_failure(evidence)
        if args.category != "auto":
            category = args.category
        elif confidence != "high":
            print(json.dumps({"status": "ignored", "reason": "non_authoritative"}, sort_keys=True))
            return 2
        result = record_incident(
            agent=args.agent,
            provider=args.provider,
            surface=args.surface,
            target=args.target,
            run_id=args.run_id,
            category=category,
            status=args.status,
            evidence=evidence,
            shed=not args.no_shed,
            credential_pool=args.credential_pool,
            resource=args.resource,
            reset_at=args.reset_at,
            reroute=args.reroute,
            next_success_at=args.next_success_at,
            extra={"subcategory": subcategory},
        )
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.command == "record-lane-round":
        try:
            result = record_lane_round(
                agent=args.agent,
                surface=args.surface,
                lane=args.lane,
                receiver_reason=args.receiver_reason,
                exit_status=args.exit_status,
                output_file=args.output_file,
                ts=args.ts,
                relay_decision_id=args.relay_decision_id,
            )
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(json.dumps(result, sort_keys=True))
        return 0
    if args.command == "summary":
        rows = _load_rows()
        by_agent: dict[str, int] = {}
        by_category: dict[str, int] = {}
        for row in rows:
            agent = str(row.get("agent") or "unknown")
            category = str(row.get("category") or "unknown")
            by_agent[agent] = by_agent.get(agent, 0) + 1
            by_category[category] = by_category.get(category, 0) + 1
        print(
            json.dumps(
                {"total": len(rows), "by_agent": by_agent, "by_category": by_category},
                sort_keys=True,
            )
        )
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
