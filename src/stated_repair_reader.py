#!/usr/bin/env python3
"""Two offload readers confirm a stated repair before `broke_later` trains the router.

Nearest: offload_guard.py, improvement_log.py - offload_guard decides whether an offload may run
and improvement_log stores notes; this one asks two readers one question about a later fix pull
request and stores their answers per pull-request pair.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

import durability_sweep

# The first READERS_NEEDED of these that are free and answer decide. Codex and Claude answered a real
# pair in 6 s each on 2027-01-01; Gemini and Cursor took about 55 s, which left 5 pairs a sweep.
READER_AGENTS = ("codex", "claude", "gemini", "cursor")
READERS_NEEDED = 2
# Gemini's tool can fall back to a Claude or GPT model (agy_fallback); that is not a second family.
FAMILY_PREFIX = {"codex": "gpt-", "claude": "claude-", "gemini": "gemini-"}
CONTEXT_LIMIT = 1300
JUDGMENTS_FILE = "stated-repair-judgments.json"
JUDGMENTS_PATH_ENV = "ORCH_STATED_REPAIR_JUDGMENTS"

RELATION_FAULT = "fault_repaired"
RELATION_LEFT_OUT = "left_out"
RELATION_ONLY_REFER = "only_refer"
RELATIONS = frozenset({RELATION_FAULT, RELATION_LEFT_OUT, RELATION_ONLY_REFER})

READERS_NOTE = "stated-repair readers"


def _state_dir() -> Path:
    return Path(os.environ.get("ORCH_STATE_DIR") or os.path.expanduser("~/.codex/orchestrator"))


def _judgments_path() -> Path:
    if override := os.environ.get(JUDGMENTS_PATH_ENV):
        return Path(override)
    return _state_dir() / JUDGMENTS_FILE


def pair_key(repo: str, earlier_number: int, fix_number: int) -> str:
    return f"{repo}#{earlier_number}:{fix_number}"


def mention_excerpt(text: str, number: int, repo: str | None, *, limit: int = CONTEXT_LIMIT) -> str:
    """Up to `limit` characters around the sentence that names the earlier PR."""
    _relation, sentence = durability_sweep.reference_relation(text, number, repo)
    if not sentence:
        flat = (text or "").strip()
        return flat[:limit]
    body = text or ""
    if len(sentence) > limit:
        # A sentence longer than the excerpt: keep the reference to the earlier PR inside it.
        ref = re.search(rf"#{number}\b", sentence) or re.search(rf"\b{number}\b", sentence)
        centre = ref.start() if ref else 0
        start = max(0, min(centre - limit // 2, len(sentence) - limit))
        return sentence[start : start + limit]
    pos = body.find(sentence)
    if pos < 0:
        chunk = sentence
    else:
        half = max(0, (limit - len(sentence)) // 2)
        start = max(0, pos - half)
        end = min(len(body), start + limit)
        if end - start < limit and start > 0:
            start = max(0, end - limit)
        chunk = body[start:end]
    return chunk[:limit]


def reader_prompt(
    earlier_title: str, later_title: str, mention_text: str, earlier_number: int
) -> str:
    return (
        f"Earlier merged pull request #{earlier_number} title:\n{earlier_title}\n\n"
        f"Later fix pull request title:\n{later_title}\n\n"
        "Text around the mention of the earlier pull request in the later one:\n"
        f"{mention_text}\n\n"
        "Does the later pull request repair a fault the earlier one introduced, add something "
        "it left out, or only refer to it?\n"
        'Answer with one JSON object only: {"relation": "fault_repaired" | "left_out" | '
        '"only_refer"}'
    )


def _parse_answer(output: str) -> str | None:
    """The reader's relation, only from a JSON object naming exactly one valid relation.

    A bare mention of a label is never an answer: "not fault_repaired" or an echo of the three
    options would otherwise read as a judgment the reader did not make."""
    text = (output or "").strip()
    if not text:
        return None
    found: set[str] = set()
    for candidate in (text, *_json_candidates(text)):
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(value, dict):
            continue
        relation = value.get("relation")
        if not isinstance(relation, str) or relation.strip() not in RELATIONS:
            return None
        found.add(relation.strip())
    if len(found) != 1:
        return None
    other_labels = {label for label in RELATIONS - found if re.search(rf"\b{label}\b", text)}
    return None if other_labels else found.pop()


def _json_candidates(text: str) -> list[str]:
    start = text.find("{")
    if start < 0:
        return []
    end = text.rfind("}")
    if end <= start:
        return []
    return [text[start : end + 1]]


def load_judgments() -> dict[str, dict[str, Any]]:
    return _load_judgments()


def save_judgments(data: dict[str, dict[str, Any]]) -> None:
    _save_judgments(data)


def _load_judgments() -> dict[str, dict[str, Any]]:
    path = _judgments_path()
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError) as exc:
        print(
            f"stated_repair_reader: load judgments failed ({type(exc).__name__})",
            file=sys.stderr,
        )
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_judgments(data: dict[str, dict[str, Any]]) -> None:
    path = _judgments_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    tmp.replace(path)


def _own_family(agent: str, result: dict | None) -> dict | None:
    """The result, or a refusal when a model of another reader's family wrote the answer."""
    model = str((result or {}).get("model") or "")
    others = tuple(prefix for name, prefix in FAMILY_PREFIX.items() if name != agent)
    if model.startswith(others):
        return {"exit": 1, "output": "", "error": f"answered by {model}, another reader's family"}
    return result


def _default_offload(agent: str, prompt: str) -> dict | None:
    """One read-only question in an empty folder: the prompt carries all there is to read.

    Not `data_only=True`: that transport is retired and refuses before any process starts, so
    from the readers' first sweep to 2026-12-30 no reader ever answered (40 of 40 refused)."""
    import dispatcher  # noqa: PLC0415
    import partitioned_review  # noqa: PLC0415

    try:
        with tempfile.TemporaryDirectory(prefix="stated-repair-") as scratch:
            result = dispatcher.offload(
                agent,
                prompt,
                cwd=scratch,
                mode="assess",
                timeout=120,
                write_boundary=partitioned_review.diff_review_boundary(agent),
                task_type="review",
            )
        return _own_family(agent, result)
    except Exception as exc:  # noqa: BLE001 - a failed reader is an unavailable reader
        print(
            f"stated_repair_reader: reader {agent} failed ({type(exc).__name__})",
            file=sys.stderr,
        )
        return None


def answer_or_reason(result: dict | None) -> tuple[str | None, str]:
    """(the relation, "") or (None, why there is none), for the asker and for the sweep's count."""
    if not result:
        return None, "no result"
    exit_code = result.get("exit")
    if exit_code is None or int(exit_code) != 0:
        return None, str(result.get("error") or f"exit {exit_code}")[:90]
    relation = _parse_answer(str(result.get("output") or ""))
    return relation, "" if relation else "no single valid answer in the output"


def held_readers() -> dict[str, str]:
    """Readers on a quota hold, with why. Asking one is refused before any process starts.

    On 2026-12-31 a sweep spent all 40 of its questions on a held Gemini and read nothing."""
    import dispatcher  # noqa: PLC0415

    holds = {agent: dispatcher.shed_hold(agent) for agent in READER_AGENTS}
    return {agent: why for agent, why in holds.items() if why}


def readers_short() -> bool:
    """Fewer readers are free than one verdict needs."""
    return len(READER_AGENTS) - len(held_readers()) < READERS_NEEDED


def _ask_reader(agent: str, prompt: str, _offload_fn: Callable[..., dict | None]) -> str | None:
    return answer_or_reason(_offload_fn(agent, prompt))[0]


def _combine(answers: dict[str, str]) -> str:
    values = [answers[agent] for agent in READER_AGENTS if agent in answers][:READERS_NEEDED]
    if len(values) < READERS_NEEDED:
        return "pending"
    if all(value == RELATION_FAULT for value in values):
        return "confirmed"
    if all(value != RELATION_FAULT for value in values):
        return "rejected"
    return "split"


def readers_note(answers: dict[str, str]) -> str:
    parts = [f"{agent}:{answers[agent]}" for agent in READER_AGENTS if agent in answers]
    return f"{READERS_NOTE} " + " ".join(parts)


def resolve(
    repo: str,
    earlier_number: int,
    earlier_title: str,
    fix_ctx: dict[str, Any],
    *,
    _offload_fn: Callable[..., dict | None] | None = None,
    judgments: dict[str, dict[str, Any]] | None = None,
    now: int | None = None,
    ask_readers: bool = True,
) -> dict[str, Any]:
    """Judge one (earlier PR, later fix PR) pair; stored answers are never asked for again."""
    offload = _offload_fn or _default_offload
    fix_number = int(fix_ctx["number"])
    key = pair_key(repo, earlier_number, fix_number)
    owned = judgments is None
    store: dict[str, dict[str, Any]] = _load_judgments() if judgments is None else judgments
    entry = dict(store.get(key) or {})
    answers = {
        agent: str(entry[agent])
        for agent in READER_AGENTS
        if agent in entry and entry[agent] in RELATIONS
    }
    later_title = str(fix_ctx.get("title") or "")
    later_body = str(fix_ctx.get("body") or "")
    later_text = f"{later_title}\n\n{later_body}"
    mention = mention_excerpt(later_text, earlier_number, repo)
    prompt = reader_prompt(earlier_title, later_title, mention, earlier_number)
    if len(answers) < READERS_NEEDED and ask_readers:
        held = held_readers()
        for agent in READER_AGENTS:
            if len(answers) >= READERS_NEEDED:
                break
            if agent in answers or agent in held:
                continue
            relation = _ask_reader(agent, prompt, offload)
            if relation is not None:
                answers[agent] = relation
        if 0 < len(answers) < READERS_NEEDED:
            store[key] = {**entry, **answers}
            if owned:
                _save_judgments(store)
    if len(answers) < READERS_NEEDED:
        pending: dict[str, Any] = {"status": "pending", "answers": answers, "pair_key": key}
        if answers:
            pending["note"] = readers_note(answers)
        return pending
    status = _combine(answers)
    entry = {
        **answers,
        "judged_at": int(now or time.time()),
        "status": status,
    }
    store[key] = entry
    if owned:
        _save_judgments(store)
    return {"status": status, "answers": answers, "pair_key": key, "note": readers_note(answers)}


def _selftest():
    text = (
        "This documentation-only repair finishes the missing acceptance evidence for merged #1297."
    )
    assert RELATION_LEFT_OUT in RELATIONS
    excerpt = mention_excerpt(text, 1297, "stranske/Orchestrator")
    assert "1297" in excerpt and len(excerpt) <= CONTEXT_LIMIT
    assert _parse_answer('{"relation": "left_out"}') == RELATION_LEFT_OUT
    assert _parse_answer('prose then {"relation": "fault_repaired"}') == RELATION_FAULT
    assert _combine({"gemini": RELATION_FAULT, "cursor": RELATION_FAULT}) == "confirmed"
    assert _combine({"gemini": RELATION_LEFT_OUT, "cursor": RELATION_ONLY_REFER}) == "rejected"
    assert _combine({"gemini": RELATION_FAULT, "cursor": RELATION_LEFT_OUT}) == "split"
    judgments: dict[str, dict[str, Any]] = {}

    def fake(agent: str, prompt: str) -> dict:
        if agent == "gemini":
            return {"exit": 0, "output": '{"relation": "left_out"}'}
        return {"exit": 0, "output": '{"relation": "only_refer"}'}

    out = resolve(
        "stranske/Orchestrator",
        1297,
        "earlier title",
        {"number": 1301, "title": "fix: docs", "body": text},
        _offload_fn=fake,
        judgments=judgments,
    )
    assert out["status"] == "rejected"
    out2 = resolve(
        "stranske/Orchestrator",
        1297,
        "earlier title",
        {"number": 1301, "title": "fix: docs", "body": text},
        _offload_fn=fake,
        judgments=judgments,
    )
    assert out2["status"] == "rejected"


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args()
    if args.selftest:
        _selftest()
        print("stated_repair_reader selftest OK")
