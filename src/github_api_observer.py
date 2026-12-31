"""Observe actual shared-reader GitHub requests without changing their disposition.

Only HTTP metadata is retained. Debug headers and response bodies never enter
an observation record; a logging failure never retries the underlying command.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any


def _lane():
    lane = os.environ.get("ORCH_API_LANE", "other")
    return (
        lane if lane in {"opener", "closer", "sync", "deployment", "metrics", "direct"} else "other"
    )


def operation_name(args):
    words = []
    for argument in args[:2]:
        word = argument.split("?", 1)[0].split("#", 1)[0]
        words.append(re.sub(r"(?<=://)[^/]*@", "", word))
    return re.sub(r"gh[hopsu]_[A-Za-z0-9_]+", "REDACTED", " ".join(words))


def observe_github(result, args, callsite):
    """Retain response metadata only; an observation failure never retries a write."""
    rows, current = [], None
    for line in (result.stderr or "").splitlines():
        request = re.match(r"^> ([A-Z]+) ([^ ?]+)(?:\?\S*)? HTTP/", line)
        if request:
            if current:
                rows.append(current)
            endpoint = request[2]
            if endpoint.lower().startswith("/repos/stranske/collab-admin"):
                current = None
                continue
            current = {
                "kind": "http",
                "method": request[1],
                "endpoint": endpoint,
                "http_status": None,
                "resource": None,
            }
        elif current:
            status = re.match(r"^< HTTP/\S+ (\d+)", line)
            header = re.match(r"^< X-Ratelimit-(\w+):\s*(\S+)", line, re.I)
            if status:
                current["http_status"] = int(status[1])
            elif header:
                key, value = header[1].lower(), header[2]
                if key in {"limit", "remaining", "reset", "used"} and value.isdecimal():
                    current[key] = int(value)
                elif key == "resource":
                    current[key] = value
    if current:
        rows.append(current)
    if len(rows) == 1 and args[1:3] == ["api", "graphql"]:
        try:
            cost = json.loads(result.stdout).get("data", {}).get("rateLimit", {}).get("cost")
            if type(cost) is int:
                rows[0]["graphql_cost"] = cost
        except (ValueError, AttributeError):
            pass
    if not rows:
        rows = [{"kind": "call", "coverage": "unknown", "http_requests_observed": 0}]
    call_id = uuid.uuid4().hex
    path = Path(
        os.environ.get(
            "LANE_API_EVENTS", str(Path.home() / ".codex/orchestrator/github-api/events.jsonl")
        )
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with path.open("a") as stream:
            os.chmod(path, 0o600)
            fcntl.flock(stream, fcntl.LOCK_EX)
            for row in rows:
                stream.write(
                    json.dumps(
                        {
                            **row,
                            "lane": _lane(),
                            "component": "shared-gh-reader",
                            "operation": operation_name(args[1:]),
                            "call_id": call_id,
                            "exit_code": result.returncode,
                            "observed_at": datetime.now().astimezone().isoformat(),
                            "callsite": callsite,
                            "coverage": row.get(
                                "coverage", "partial" if result.returncode == 124 else "complete"
                            ),
                        },
                        sort_keys=True,
                    )
                    + "\n"
                )
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        result.api_observation_error = type(exc).__name__
        print(
            "shared GitHub reader API attribution unavailable: " + type(exc).__name__,
            file=sys.stderr,
        )
    # Debug may contain private bodies and headers. Only ordinary CLI errors return.
    stderr = result.stderr or ""
    stderr = "\n".join(re.findall(r"(?m)^(?:gh:|GraphQL:|HTTP \d+).*", stderr))
    result.stderr = re.sub(r"gh[hopsu]_[A-Za-z0-9_]+", "REDACTED", stderr)
    if result.returncode and not result.stderr:
        result.stderr = f"gh failed (exit {result.returncode}); see observed HTTP metadata"
    result.http_events = rows
    return result


def run_gh(args, *, timeout_s, callsite):
    command = ["gh", *args]
    environment = dict(os.environ)
    environment["GH_DEBUG"] = "api"
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            env=environment,
        )
    except subprocess.TimeoutExpired as exc:

        def decode(value):
            return value.decode(errors="replace") if isinstance(value, bytes) else value or ""

        partial = observe_github(
            subprocess.CompletedProcess(command, 124, decode(exc.stdout), decode(exc.stderr)),
            command,
            callsite,
        )
        exc.stderr = partial.stderr
        raise
    return observe_github(result, command, callsite)


# How many independent gh reads one caller keeps in flight (2026-12-11). The weekly switch review
# made 178 reads one after another, about 0.84 s each, in per-repo loops whose bodies do not depend
# on each other. Four overlaps them without turning one report into a burst against the account's
# shared API quota.
PARALLEL_READS = 4

# One cap across every `map_in_order` caller in this process. Nested pools (switch-review sections
# each running per-repo loops) used to multiply the per-caller four-worker limit.
_GH_READ_SLOTS = threading.Semaphore(PARALLEL_READS)


def _with_gh_slot(fn: Callable, item: Any) -> Any:
    with _GH_READ_SLOTS:
        return fn(item)


def map_in_order(
    fn: Callable,
    items: Iterable,
    *,
    workers: int = PARALLEL_READS,
    abort_if: Callable[[Any], bool] | None = None,
) -> list:
    """`[fn(item) for item in items]`, with up to `workers` calls in flight. Results come back in
    the items' order, so a caller that merges them in that order builds exactly what its serial
    loop built. At most `PARALLEL_READS` `fn` calls run at once process-wide.

    When `abort_if` is set and a result satisfies it, later items are not started and any still-
    pending work is cancelled; the list stops at that index. The first exception in item order is
    raised and cancels not-yet-retrieved work the same way."""
    items = list(items)
    count = len(items)
    if count == 0:
        return []
    if workers <= 1 or count == 1:
        out: list = []
        for item in items:
            value = _with_gh_slot(fn, item)
            out.append(value)
            if abort_if is not None and abort_if(value):
                return out
        return out

    max_workers = min(workers, count)
    futures: dict[int, Any] = {}
    next_submit = 0
    out = []

    def submit(idx: int) -> None:
        if idx not in futures and idx < count:
            futures[idx] = pool.submit(_with_gh_slot, fn, items[idx])

    def cancel_pending() -> None:
        for future in futures.values():
            future.cancel()

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        if abort_if is None:
            while next_submit < min(max_workers, count):
                submit(next_submit)
                next_submit += 1

        for i in range(count):
            if abort_if is not None:
                submit(i)
            elif i not in futures:
                break
            future = futures.pop(i)
            try:
                value = future.result()
            except Exception:
                cancel_pending()
                pool.shutdown(wait=False, cancel_futures=True)
                raise
            out.append(value)
            if abort_if is not None and abort_if(value):
                cancel_pending()
                pool.shutdown(wait=False, cancel_futures=True)
                return out
            if abort_if is None and next_submit < count:
                submit(next_submit)
                next_submit += 1
            elif abort_if is not None:
                next_submit = max(next_submit, i + 1)
                while next_submit < count and next_submit <= i + max_workers:
                    submit(next_submit)
                    next_submit += 1
        return out
