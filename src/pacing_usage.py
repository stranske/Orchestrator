"""Local pacing evidence I/O. No credentials, browser scraping or provider calls.

Codex: freshest scheduled app-server poll or session rollout weekly primary.
Claude: freshest scheduled /usage all-models week or desktop percentage history.
Polls: ~/.codex/orchestrator/usage-poll/{codex,claude}-usage.json; original ts
controls freshness. Weekly poll reset epochs define T1, T0=T1-7d. Fresh Codex
credit statuses/expiries are authoritative; no identifiers enter pacing evidence.
Fallback: agent-specific weekly-*.json plus timestamp-matched quota calibration.
Mixed-agent ccusage totals are never silently attributed to Codex or Claude.
"""

from __future__ import annotations

import bisect
import collections
import hashlib
import json
import math
import os
import re
import statistics
import sys
import tempfile
import time
from bisect import bisect_right
from pathlib import Path

import pacing

STATE_DIR = Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex/orchestrator"))
RESETS_FILE = STATE_DIR / "capacity-resets.json"
CALIBRATION_FILE = STATE_DIR / "capacity-calibration.json"
CLAUDE_USAGE = Path.home() / "Library/Application Support/Claude/plan-usage-history.json"
CLAUDE_USAGE_MAX_AGE_SECONDS = pacing.CLAUDE_USAGE_MAX_AGE_SECONDS
CLAUDE_PROJECTS = Path(os.environ.get("ORCH_CLAUDE_PROJECTS", Path.home() / ".claude/projects"))
HANDOFF = Path.home() / ".codex/handoff"
SNAPSHOTS = Path.home() / ".codex/usage-snapshots"
CODEX_SESSIONS = Path.home() / ".codex/sessions"
ROLLOUT_FILE_LIMIT = 300
POLL_DIR = STATE_DIR / "usage-poll"
POLL_HISTORY_TAIL_BYTES = 2 * 1024 * 1024
# Claude's quota tracks price, not raw tokens: cache reads are most of the raw count at a tenth of the input price.
# Raw tokens per provider percent moved 1.3e9..3.6e9 between weeks; these list-price ratios (input 1, output 5,
# cache write 1.25, cache read 0.1) cut the replay error against 1,474 true /usage readings from 0.166 to 0.125
# (median |est/true-1|, poll stale 24 h). Units only cancel within one weighting, so the event cache version moves.
CLAUDE_TOKEN_WEIGHTS = {
    "input_tokens": 1.0,
    "output_tokens": 5.0,
    "cache_creation_input_tokens": 1.25,
    "cache_read_input_tokens": 0.1,
}
CLAUDE_EVENT_CACHE_VERSION = 2
# A pair below this fraction is integer-percent noise (1% of a week is +-50%); 100% is clamped by the provider.
MIN_PAIR_FRACTION = 0.05


def read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def read_rows(path: Path) -> list[dict]:
    rows = []
    bad = 0
    try:
        with path.open() as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    if isinstance(row, dict):
                        rows.append(row)
                    else:
                        bad += 1
                except ValueError:
                    bad += 1
    except OSError:
        return []
    if bad:
        print(f"FYI {path.name}: {bad} malformed rows omitted", file=sys.stderr)
    return rows


def read_poll_tail(path: Path) -> list[dict]:
    """Bound hot-path reads independently of poller installation/rotation age."""
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            offset = max(0, size - POLL_HISTORY_TAIL_BYTES)
            stream.seek(offset)
            if offset:
                stream.readline(POLL_HISTORY_TAIL_BYTES)  # Discard a possibly partial record.
            payload = stream.read(POLL_HISTORY_TAIL_BYTES)
    except OSError:
        return []
    if offset:
        print(
            f"FYI {path.name}: tail limited to {POLL_HISTORY_TAIL_BYTES} bytes; "
            f"older_bytes_omitted={size - len(payload)}",
            file=sys.stderr,
        )
    rows, bad = [], 0
    for line in payload.splitlines():
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError
            rows.append(row)
        except ValueError:
            bad += 1
    if bad:
        print(f"FYI {path.name}: {bad} malformed tail rows omitted", file=sys.stderr)
    return rows


def append_rows(path: Path, rows: list[dict]) -> None:
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        for row in rows:
            stream.write(json.dumps(row, allow_nan=False) + "\n")
        stream.flush()
        fcntl.flock(stream, fcntl.LOCK_UN)


def reset_inventory(path: Path, now: float) -> tuple[dict, list[str]]:
    data = read_json(path)
    if not isinstance(data, dict):
        return {}, ["FYI resets=unknown: capacity-resets.json absent or unreadable"]
    messages = []
    for pool in ("codex", "claude"):
        entries = data.get(pool)
        if not isinstance(entries, list) or any(not isinstance(e, dict) for e in entries):
            data.pop(pool, None)
            messages.append(f"FYI {pool}: resets=unknown; invalid or missing inventory")
            continue
        if any(pacing.timestamp(e.get("expires")) is None for e in entries):
            data.pop(pool, None)
            messages.append(f"FYI {pool}: resets=unknown; invalid expiry")
            continue
        for entry in entries:
            if entry.get("consumed_at"):
                messages.append(f"FYI {pool}: reset consumed at {entry['consumed_at']}")
            elif (expiry := pacing.timestamp(entry["expires"])) is not None and expiry <= now:
                messages.append(f"FYI {pool}: reset expired {entry['expires']}")
            else:
                messages.append(
                    f"FYI {pool}: reset expires {entry['expires']}; "
                    "hand-file estimate; fresh provider expiries take precedence"
                )
    return data, messages


def weekly_tokens(path: Path, pool: str) -> list[dict]:
    data = read_json(path)
    if not isinstance(data, dict):
        return []
    rows = []
    for row in data.get("weekly", []):
        agents = (row.get("metadata") or {}).get("agents")
        if row.get("agent") != pool and agents != [pool]:
            continue
        start = pacing.timestamp(row.get("period"))
        tokens = row.get("totalTokens")
        if start is not None and isinstance(tokens, (int, float)) and tokens >= 0:
            rows.append(dict(period_start=start, tokens=tokens))
    return rows


def rollout_observations(root: Path, now: float, *, stats: dict | None = None) -> list[dict]:
    """Cache sanitized observations and append offsets; never cache raw payloads.

    Rollouts are append-only. Inode, size, mtime and boundary fingerprints detect
    replacement/truncation before reusing an offset. Incomplete final lines are
    retried. Cache failure affects speed only, never source freshness or admission.
    """
    started = time.monotonic()
    root_key = hashlib.sha256(str(root.resolve()).encode()).hexdigest()
    cache_path = Path(tempfile.gettempdir()) / f"orch-pacing-{os.getuid()}-{root_key}.json"
    cache = read_json(cache_path)
    cache = cache if isinstance(cache, dict) else {}
    cached = cache.get("files", {}) if cache.get("version") == 1 else {}
    unreadable = vanished = total_files = 0
    candidates = []
    try:
        for path in root.glob("**/rollout-*.jsonl"):
            total_files += 1
            try:
                candidates.append((path.stat().st_mtime, path))
            except FileNotFoundError:
                vanished += 1
                unreadable += 1
            except OSError:
                unreadable += 1
    except OSError:
        unreadable += 1
    files = [path for _, path in sorted(candidates, key=lambda pair: pair[0], reverse=True)]
    omitted = max(0, len(files) - ROLLOUT_FILE_LIMIT)
    rows: list[dict] = []
    updated = {}
    malformed = files_read = files_cached = bytes_read = 0
    for path in files[:ROLLOUT_FILE_LIMIT]:
        try:
            stat = path.stat()
            prior = cached.get(str(path), {})
            with path.open("rb") as stream:
                offset = prior.get("offset", 0)
                prefix_size = min(offset, 4096)
                prefix = hashlib.sha256(stream.read(prefix_size)).hexdigest()
                stream.seek(max(0, offset - 4096))
                boundary = hashlib.sha256(stream.read(min(offset, 4096))).hexdigest()
                reusable = (
                    prior.get("inode") == stat.st_ino
                    and prior.get("device") == stat.st_dev
                    and stat.st_size >= prior.get("size", 0) >= offset
                    and prior.get("prefix") == prefix
                    and prior.get("boundary") == boundary
                    and (
                        stat.st_size > prior.get("size", 0)
                        or stat.st_mtime_ns == prior.get("mtime")
                    )
                )
                file_rows = prior.get("rows", []) if reusable else []
                file_bad = prior.get("malformed", 0) if reusable else 0
                offset = offset if reusable else 0
                stream.seek(offset)
                if reusable and offset == stat.st_size:
                    files_cached += 1
                else:
                    files_read += 1
                while line := stream.readline():
                    bytes_read += len(line)
                    if not line.endswith(b"\n"):
                        break
                    offset = stream.tell()
                    if b'"token_count"' not in line or b'"rate_limits"' not in line:
                        continue
                    try:
                        event = json.loads(line)
                        payload = event.get("payload") or {}
                        limits = payload.get("rate_limits") or {}
                        primary = limits.get("primary") or {}
                        secondary = limits.get("secondary") or {}
                        ts = pacing.timestamp(event.get("timestamp"))
                        percent = primary.get("used_percent")
                        end = pacing.timestamp(primary.get("resets_at"))
                        if (
                            event.get("type") == "event_msg"
                            and payload.get("type") == "token_count"
                            and primary.get("window_minutes") == 10080
                            and ts is not None
                            and end is not None
                            and isinstance(percent, (int, float))
                            and 0 <= percent <= 100
                        ):
                            short = secondary.get("used_percent")
                            file_rows.append(
                                dict(
                                    ts=ts,
                                    used_fraction=percent / 100,
                                    period_end=end,
                                    short_used_fraction=(
                                        short / 100
                                        if secondary.get("window_minutes") == 300
                                        and isinstance(short, (int, float))
                                        and 0 <= short <= 100
                                        else None
                                    ),
                                    source="codex-rollout:rate_limits.primary",
                                )
                            )
                    except (ValueError, TypeError, AttributeError):
                        file_bad += 1
                stream.seek(0)
                prefix = hashlib.sha256(stream.read(min(offset, 4096))).hexdigest()
                stream.seek(max(0, offset - 4096))
                boundary = hashlib.sha256(stream.read(min(offset, 4096))).hexdigest()
                updated[str(path)] = dict(
                    inode=stat.st_ino,
                    device=stat.st_dev,
                    size=stat.st_size,
                    mtime=stat.st_mtime_ns,
                    offset=offset,
                    prefix=prefix,
                    boundary=boundary,
                    rows=file_rows,
                    malformed=file_bad,
                )
                rows.extend(r for r in file_rows if r["ts"] <= now)
                malformed += file_bad
        except FileNotFoundError:
            vanished += 1
            unreadable += 1
        except OSError:
            unreadable += 1
    try:
        # Private temporary + atomic replace: concurrent readers see a complete cache.
        with tempfile.NamedTemporaryFile(mode="w", dir=cache_path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(dict(version=1, files=updated), stream, allow_nan=False)
        temporary.replace(cache_path)
    except OSError:
        print(
            "FYI codex rollout cache unavailable; source scan remains authoritative",
            file=sys.stderr,
        )
    scan = dict(
        duration_seconds=round(time.monotonic() - started, 4),
        files_read=files_read,
        files_cached=files_cached,
        bytes_read=bytes_read,
        total_files=total_files,
        omitted=omitted,
        malformed=malformed,
        unreadable_files=unreadable,
        vanished_files=vanished,
    )
    if stats is not None:
        stats.update(scan)
    print(
        "FYI codex rollout scan: " + ", ".join(f"{k}={v}" for k, v in scan.items()), file=sys.stderr
    )
    return sorted(rows, key=lambda r: r["ts"])


def codex_rollout_usage(root: Path, now: float) -> dict | None:
    stats: dict = {}
    rows = rollout_observations(root, now, stats=stats)
    if not rows:
        return None
    return dict(rows[-1], **reset_changes(rows), scan=stats)


def reset_changes(rows: list[dict]) -> dict:
    rows = sorted(rows, key=lambda r: r["ts"])
    resets = []
    signals = []
    for left, right in zip(rows, rows[1:]):
        dropped = right["used_fraction"] < left["used_fraction"]
        shift = right["period_end"] - left["period_end"]
        if right["ts"] > left["ts"] and (abs(shift) > 1 or dropped):
            signals.append(right["ts"])
            # Real concurrent rollouts contain percent reversals and epoch jitter.
            # An early rollover needs BOTH independent signals; ordinary scheduled
            # rollover grants a new period without spending a bank entry.
            early = right["period_end"] - pacing.PERIOD_SECONDS < left["period_end"] - 1
            if dropped and shift > pacing.TICK_SECONDS and early:
                resets.append(right["ts"])
    return dict(reset_events=sorted(set(resets)), reset_signals=sorted(set(signals)))


def consume_detected_resets(inventory: dict, datum: dict, *, now: float, record: bool) -> list[str]:
    """Idempotently debit oldest-expiring bank entries, preserving the audit trail."""
    poll = datum.get("poll") or {}
    if poll.get("fresh"):
        # A plan rollover is not proof of a credit consumption. Never mutate the
        # hand inventory while the provider supplies the actual inventory.
        return [
            "FYI codex: fresh poll inventory; auto-debit disabled; "
            f"reset signals={len(datum.get('reset_signals', []))}; "
            f"available={poll.get('resets_available', 'unknown')}"
        ]
    entries = inventory.get("codex")
    if not isinstance(entries, list):
        return []
    messages = [
        f"FYI codex: reset signals={len(datum.get('reset_signals', []))}; "
        f"confirmed bank consumptions={len(datum.get('reset_events', []))}; "
        "auto-debit requires usage drop + >one-tick advance of T1 before scheduled rollover"
    ]
    baseline = pacing.timestamp(inventory.get("observed_at")) or 0
    if poll.get("resets") is not None and poll.get("ts") is not None:
        baseline = max(baseline, poll["ts"])
    consumed = {pacing.timestamp(e.get("consumed_at")) for e in entries}
    for ts in datum.get("reset_events", []):
        if ts <= baseline or ts in consumed:
            continue
        bank = sorted(
            pacing.active_resets(entries, ts), key=lambda e: pacing.timestamp(e["expires"]) or 0
        )
        if not bank:
            messages.append(
                f"FYI codex: reset detected at {ts:.0f}; no recorded bank entry available"
            )
            continue
        bank[0]["consumed_at"] = ts
        consumed.add(ts)
        messages.append(
            f"FYI codex: auto-consumed oldest-expiring reset at {ts:.0f}; expires={bank[0]['expires']}"
        )
    if record and datum.get("ts") is not None:
        inventory["observed_at"] = max(baseline, datum["ts"])
        temporary = RESETS_FILE.with_suffix(".tmp")
        temporary.write_text(json.dumps(inventory, indent=2) + "\n")
        temporary.replace(RESETS_FILE)
    return messages


def fraction(value):
    return value / 100 if isinstance(value, (int, float)) and 0 <= value <= 100 else None


def polled_usage(pool: str, now: float, directory: Path | None = None, *, data=None) -> dict:
    """Allowlist poll fields once for selection, marker recovery, health and reports."""
    directory = POLL_DIR if directory is None else directory
    data = read_json(directory / f"{pool}-usage.json") if data is None else data
    data = data if isinstance(data, dict) else {}
    ts = pacing.timestamp(data.get("ts"))
    if ts is not None and ts > now:
        ts = None
    window = data.get("primary" if pool == "codex" else "weekly") or {}
    if not isinstance(window, dict):
        window = {}
    used = fraction(window.get("used_percent"))
    end = pacing.timestamp(window.get("resets_at"))
    valid = used is not None and end is not None
    if pool == "codex":
        valid = valid and window.get("window_minutes") == 10080
    elif pool == "gemini":
        valid = valid and window.get("id") == "gemini-weekly"
    else:
        valid = valid and str(window.get("label", "")).lower() == "all models"
    short_key = "secondary" if pool == "codex" else "five_hour" if pool == "gemini" else "session"
    short = data.get(short_key) or {}
    if not isinstance(short, dict):
        short = {}
    age = now - ts if ts is not None else None
    fresh = valid and age is not None and age <= pacing.STALE_AFTER_SECONDS
    poll: dict = dict(
        ts=ts,
        age=age,
        fresh=fresh,
        valid=valid,
        ticks_missed=max(0, int(age // pacing.POLL_TICK_SECONDS) - 1) if age is not None else None,
    )
    if pool in ("claude", "gemini") and valid and end is not None and end <= now:
        old_end = end
        end += (int((now - end) // pacing.PERIOD_SECONDS) + 1) * pacing.PERIOD_SECONDS
        poll.update(observed_period_end=old_end, rolled_period_end=end)
        used = None  # An expired weekly window always describes the old period.
        poll["fresh"] = False
    if pool == "codex":
        credits = data.get("reset_credits")
        entries = None
        if isinstance(credits, list) and all(
            isinstance(c, dict)
            and pacing.timestamp(c.get("expires_at")) is not None
            and isinstance(c.get("status"), str)
            for c in credits
        ):
            entries = [
                dict(expires=c["expires_at"], source="codex-app-server")
                for c in credits
                if c["status"] == "available" and (pacing.timestamp(c["expires_at"]) or 0) > now
            ]
        poll.update(resets=entries, resets_available=len(entries) if entries is not None else None)
        # Codex stopped reporting a five-hour window in December 2026: `secondary` is an explicit null.
        # True only on that answer plus the provider's own word that ordinary use is open. A missing
        # field, a window it could not parse (`warnings`) or a reached limit is unknown, never open.
        poll["open_without_short_window"] = (
            fresh
            and "secondary" in data
            and data["secondary"] is None
            and not data.get("warnings")
            and data.get("ordinary_usage_allowed") is True
            and "rate_limit_reached_type" in data
            and data["rate_limit_reached_type"] is None
        )
    else:
        poll["all_models_used_fraction"] = used
        poll["weekly_buckets"] = [
            dict(
                label=b["label"],
                used_fraction=fraction(b.get("used_percent")),
                period_end=pacing.timestamp(b.get("resets_at")),
            )
            for b in (data.get("buckets") or [])
            if isinstance(b, dict)
            and b.get("kind") == "week"
            and isinstance(b.get("label"), str)
            and b["label"].lower() != "all models"
        ]
    return dict(
        ts=ts,
        used_fraction=used if valid else None,
        period_end=end,
        short_used_fraction=(
            fraction(short.get("used_percent"))
            if pool in ("claude", "gemini") or short.get("window_minutes") == 300
            else None
        ),
        source=(
            "codex-app-server:account/rateLimits/read"
            if pool == "codex"
            else "agy:/usage" if pool == "gemini" else "claude-cli:/usage"
        ),
        poll=poll,
    )


def poller_health(pool: str, poll: dict) -> list[str]:
    age, ticks = poll.get("age"), poll.get("ticks_missed")
    age = round(age, 1) if age is not None else "unknown"
    ticks = round(ticks, 2) if ticks is not None else "unknown"
    allowance = f"allowance={pacing.POLL_STALE_TICKS} ticks/{pacing.STALE_AFTER_SECONDS}s"
    lines = [
        f"POLLER {pool}: last ok ts={poll.get('ts')}; age={age}; "
        f"ticks missed={ticks}; {allowance}; valid={poll.get('valid')}"
    ]
    if poll.get("rolled_period_end") is not None:
        lines.append(
            f"FYI {pool}: old T1={poll['observed_period_end']}; "
            f"rolled T1={poll['rolled_period_end']}; poll age={age}s; "
            "new-period usage requires a new-period observation"
        )
    if not poll.get("fresh"):
        lines.append(
            f"POLLER STALE: {pool} age={age}s — launchd com.stranske.usage-poll; "
            f"{allowance}; drain: successful scheduled poll"
        )
    return lines


def poll_coverage(
    start: float,
    end: float,
    *,
    now: float,
    snapshots: list[dict] | None = None,
    stats: dict | None = None,
) -> tuple[int, int]:
    """A slot uses each provider's latest valid poll at/before its timestamp.

    The one stale allowance applies to that poll, including a pre-period poll.
    A gap over the allowance leaves at least one slot uncovered even between ticks.
    Snapshot freshness remains an independent requirement for passes 2 and 3.
    """
    ticks = range(int(start), int(end), pacing.POLL_TICK_SECONDS)
    present = {}
    gaps = []
    for pool in ("codex", "claude"):
        rows = read_rows(POLL_DIR / f"{pool}-usage.ndjson")
        latest = read_json(POLL_DIR / f"{pool}-usage.json")
        if isinstance(latest, dict):
            rows.append(latest)
        timestamps = sorted(
            {
                datum["ts"]
                for row in rows
                if (datum := polled_usage(pool, now, data=row))["poll"]["valid"]
                and datum["ts"] is not None
                and datum["ts"] <= end
            }
        )
        slots = set()
        for slot, tick in enumerate(ticks):
            index = bisect_right(timestamps, tick) - 1
            if index >= 0 and tick - timestamps[index] <= pacing.STALE_AFTER_SECONDS:
                slots.add(slot)
        present[pool] = slots
        prior = bisect_right(timestamps, start) - 1
        points = (
            ([timestamps[prior]] if prior >= 0 else [start])
            + [ts for ts in timestamps if start < ts < end]
            + [end]
        )
        gaps.append(max((b - a for a, b in zip(points, points[1:])), default=0))
    covered = present["codex"] & present["claude"]
    if snapshots is not None:
        covered = {
            slot
            for slot in covered
            if all(
                (observed_agents(snapshots, int(start) + slot * pacing.POLL_TICK_SECONDS) or {})
                .get(pool, {})
                .get("state")
                in ("ok", "warn", "shed")
                for pool in ("codex", "claude")
            )
        }
    longest_gap = max(gaps, default=0)
    covered_count = len(covered)
    if covered_count == len(ticks) and covered_count and longest_gap > pacing.STALE_AFTER_SECONDS:
        # Sampling can miss a stale interval that starts and ends between ticks.
        covered_count -= 1
    if stats is not None:
        stats["longest_gap"] = longest_gap
    return covered_count, len(ticks)


def observed_agents(snapshots: list[dict], ts: float) -> dict | None:
    """The latest snapshot's pool states at `ts`: snapshots are hourly (pacing.SNAPSHOT_STALE_AFTER_SECONDS)."""
    matches = [s for s in snapshots if 0 <= ts - s["ts"] <= pacing.SNAPSHOT_STALE_AFTER_SECONDS]
    return max(matches, key=lambda s: s["ts"])["agents"] if matches else None


def claude_token_events(
    root: Path, start: float, now: float, *, stats: dict | None = None
) -> list[dict]:
    """Read ccusage's timestamped Claude input; cache sanitized per-file totals.

    Re-read changed files in full so truncation, rotation and streaming updates
    cannot reuse an obsolete offset. Unchanged historical files need no JSONL read.
    Cache all timestamps so moving the observation clock never hides future rows.
    """
    root_key = hashlib.sha256(str(root.resolve()).encode()).hexdigest()
    cache_path = Path(tempfile.gettempdir()) / f"orch-claude-events-{os.getuid()}-{root_key}.json"
    cache = read_json(cache_path)
    cached = (
        cache.get("files", {})
        if isinstance(cache, dict) and cache.get("version") == CLAUDE_EVENT_CACHE_VERSION
        else {}
    )
    cached = cached if isinstance(cached, dict) else {}
    events = {}
    updated = {}
    files_read = files_cached = 0
    for path in sorted(root.glob("**/*.jsonl")):
        try:
            stat = path.stat()
            identity = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]
            prior = cached.get(str(path), {})
            if prior.get("identity") == identity:
                rows = prior["rows"]
                files_cached += 1
            else:
                file_events = {}
                files_read += 1
                with path.open(encoding="utf-8", errors="replace") as stream:
                    for line in stream:
                        if '"usage"' not in line:
                            continue
                        try:
                            row = json.loads(line)
                            ts = pacing.timestamp(row.get("timestamp"))
                            message = row.get("message") or {}
                            usage = message.get("usage") or {}
                            if row.get("type") != "assistant" or ts is None:
                                continue
                            fields = tuple(CLAUDE_TOKEN_WEIGHTS)
                            values = [usage.get(k, 0) for k in fields]
                            if not usage or not all(
                                isinstance(v, (int, float)) and math.isfinite(v) and v >= 0
                                for v in values
                            ):
                                continue
                            key = (message.get("id"), row.get("requestId"))
                            if not key[0]:
                                continue
                            # Price-weighted tokens (CLAUDE_TOKEN_WEIGHTS); the key keeps its name.
                            weighted = sum(
                                CLAUDE_TOKEN_WEIGHTS[k] * v for k, v in zip(fields, values)
                            )
                            if not math.isfinite(weighted):
                                # A finite count can overflow once weighted (4e307 * 5); one corrupt row
                                # must not make the cache write raise and abort the whole collection.
                                continue
                            file_events[key] = dict(
                                agent="claude", ts=ts, totalTokens=weighted, message_key=key
                            )
                        except (ValueError, TypeError, AttributeError):
                            continue
                rows = list(file_events.values())
            updated[str(path)] = dict(identity=identity, rows=rows)
            for row in rows:
                if start <= row["ts"] <= now:
                    events[tuple(row["message_key"])] = {
                        k: v for k, v in row.items() if k != "message_key"
                    }
        except OSError:
            continue
    if files_read or set(updated) != set(cached):
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", dir=cache_path.parent, delete=False
            ) as stream:
                temporary = Path(stream.name)
                json.dump(
                    dict(version=CLAUDE_EVENT_CACHE_VERSION, files=updated), stream, allow_nan=False
                )
            temporary.replace(cache_path)
        except OSError:
            print(
                "FYI Claude event cache unavailable; source scan remains authoritative",
                file=sys.stderr,
            )
    if stats is not None:
        stats.update(files_read=files_read, files_cached=files_cached)
    return sorted(events.values(), key=lambda r: r["ts"])


def claude_window(rows: list[dict], start: float, end: float, observed_at: float) -> dict:
    """Build a Claude-only ccusage sample from timestamped, possibly mixed rows."""
    tokens = sum(
        r["totalTokens"]
        for r in rows
        if r.get("agent") == "claude"
        and (ts := pacing.timestamp(r.get("ts"))) is not None
        and start <= ts <= min(end, observed_at)
    )
    return dict(agent="claude", period_start=start, period_end=end, ts=observed_at, tokens=tokens)


def claude_bounds(ts: float, end=None) -> tuple[float, float]:
    """The Claude week containing ``ts``, rolled from the authoritative end when known."""
    finish = pacing.timestamp(end)
    if finish is None:
        finish = pacing.CLAUDE_RESET_ANCHOR
    finish += math.floor((ts - finish) / pacing.PERIOD_SECONDS) * pacing.PERIOD_SECONDS
    if finish <= ts:
        finish += pacing.PERIOD_SECONDS
    return finish - pacing.PERIOD_SECONDS, finish


def claude_pair_cap(
    desktop: list[dict],
    events: list[dict],
    start: float,
    end: float,
    now: float,
    authoritative_end=None,
    provider: list[dict] | None = None,
) -> tuple[float | None, int]:
    """Tokens per whole week, from (provider fraction, local tokens) pairs.

    The NEWEST pair inside the current week sets the cap, from either source, in either direction. Until
    2026-12-10 the cap was the median of every desktop pair ever seen, only lowered by a provider pair: 24 of
    its 62 pairs were repeats from one saturated evening, the current week's pairs (3.5e9-3.8e9) could not
    raise it from 1.58e9, and the estimate read 1.73 against a true 0.79. With no pair in the week yet, the
    newest pair of each earlier week votes once (median), so repeated samples cannot outvote other weeks.
    """
    # One prefix sum serves every contemporaneous observation.
    ordered = sorted((r for r in events if r.get("agent") == "claude"), key=lambda r: r["ts"])
    times = [r["ts"] for r in ordered]
    prefix = [0]
    for event in ordered:
        prefix.append(prefix[-1] + event["totalTokens"])
    pairs = []  # (ts, fraction, window_start, window_end)
    for row in desktop:
        ts = row["t"] / 1000
        if ts <= now:
            pairs.append((ts, row["u"]["sd"] / 100, *claude_bounds(ts, authoritative_end)))
    for row in provider or []:
        if start <= row["ts"] <= now and row["period_end"] == end:
            pairs.append((row["ts"], row["used_fraction"], start, end))
    pairs = sorted(p for p in pairs if MIN_PAIR_FRACTION <= p[1] < 1)

    def cap_of(pair):
        ts, fraction, window_start, _ = pair
        total = (
            prefix[bisect.bisect_right(times, ts)] - prefix[bisect.bisect_left(times, window_start)]
        )
        return total / fraction if total > 0 else None

    current = [p for p in pairs if p[3] == end and start <= p[0]]
    for pair in reversed(current):
        if (cap := cap_of(pair)) is not None:
            return cap, len(current)
    newest = {}
    for pair in pairs:
        if pair[3] < end:
            newest[pair[3]] = pair
    estimates = [c for p in newest.values() if (c := cap_of(p)) is not None]
    return (statistics.median(estimates) if estimates else None), len(estimates)


def produce_claude_sample(
    now: float,
    desktop: list[dict],
    destination: Path,
    root: Path,
    authoritative_end=None,
    provider: list[dict] | None = None,
) -> tuple[dict | None, float | None, int]:
    start, end = claude_bounds(now, authoritative_end)
    # A bounded cache keeps repeated reports stable and avoids rescanning logs on
    # every capacity read. Source changes invalidate it immediately.
    metadata = []
    for p in sorted(root.glob("**/*.jsonl")):
        try:
            stat = p.stat()
        except OSError:
            continue  # Rotated away between glob and stat; the scan skips it too.
        metadata.append((str(p), stat.st_mtime_ns, stat.st_size))
    signature = hashlib.sha256(
        json.dumps([metadata, desktop, provider], sort_keys=True).encode()
    ).hexdigest()
    cached = read_json(destination) or {}
    if (
        cached.get("signature") == signature
        and cached.get("period_start") == start
        and cached.get("period_end") == end
        and 0 <= now - cached.get("ts", 0) < pacing.TICK_SECONDS
    ):
        return cached, cached.get("cap_estimate"), cached.get("cap_pair_count", 0)
    earliest = min([start] + [claude_bounds(r["t"] / 1000, authoritative_end)[0] for r in desktop])
    events = claude_token_events(root, earliest, now)
    if not events and not provider:
        return None, None, 0
    sample = claude_window(events, start, end, now)
    cap, pairs = claude_pair_cap(desktop, events, start, end, now, authoritative_end, provider)
    sample.update(signature=signature, cap_estimate=cap, cap_pair_count=pairs)
    # Keep this producer in writable runtime state, never mutate desktop/ccusage originals.
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=destination.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(sample, stream, allow_nan=False)
        temporary.replace(destination)
    except OSError as exc:
        print(f"FYI Claude fallback sample could not be persisted: {exc}", file=sys.stderr)
    return sample, cap, pairs


def usage(
    pool: str,
    now: float,
    calibration: dict,
    snapshots: Path = SNAPSHOTS,
    claude_path: Path = CLAUDE_USAGE,
    sessions: Path | None = None,
    poll_dir: Path | None = None,
    handoff: Path | None = None,
    claude_projects: Path | None = None,
) -> dict:
    del handoff  # accepted for call-site compatibility; unused by the reader
    polled = polled_usage(pool, now, poll_dir)
    candidates = []
    if polled["ts"] is not None and (
        polled["used_fraction"] is not None or polled["poll"].get("rolled_period_end") is not None
    ):
        candidates.append(polled)
    if pool == "codex":
        observed = codex_rollout_usage(CODEX_SESSIONS if sessions is None else sessions, now)
        if observed is not None:
            candidates.append(observed)
    # A valid poll's (rolled) reset time stays authoritative even when its usage is
    # stale or describes the old week; the fallback is aligned to it.
    authoritative_end = (
        polled["period_end"]
        if polled["poll"].get("valid")
        else calibration.get("claude_period_end")
    )
    produced = None
    pair_cap = None
    pair_count = 0
    desktop_age = None
    desktop_ts = None
    provider = []
    if pool == "claude":
        data = read_json(claude_path) or {}
        rows = data.get("samples", []) if isinstance(data, dict) else []
        rows = rows if isinstance(rows, list) else []
        valid = [
            r
            for r in rows
            if isinstance(r, dict)
            and isinstance(r.get("t"), (int, float))
            and isinstance(r.get("u"), dict)
            and isinstance(r["u"].get("sd"), (int, float))
            and math.isfinite(r["t"])
            and 0 <= r["t"] / 1000 <= now
            and 0 <= r["u"]["sd"] <= 100
        ]
        if valid:
            row = max(valid, key=lambda r: r["t"])
            ts = row["t"] / 1000
            desktop_ts = ts
            desktop_age = now - ts
            if desktop_age <= CLAUDE_USAGE_MAX_AGE_SECONDS:
                candidates.append(
                    dict(
                        used_fraction=(
                            row["u"]["sd"] / 100
                            if not polled["poll"].get("rolled_period_end")
                            or ts >= polled["period_end"] - pacing.PERIOD_SECONDS
                            else None
                        ),
                        period_end=authoritative_end,
                        ts=ts,
                        short_used_fraction=(
                            row["u"]["fh"] / 100
                            if isinstance(row["u"].get("fh"), (int, float))
                            and 0 <= row["u"]["fh"] <= 100
                            else None
                        ),
                        source="claude-desktop",
                        sample_age_s=desktop_age,
                        desktop_sample_age_s=desktop_age,
                        desktop_sample_ts=desktop_ts,
                    )
                )
        root = CLAUDE_PROJECTS if claude_projects is None else claude_projects
        cache_key = hashlib.sha256(str(root.resolve()).encode()).hexdigest()
        destination = (
            Path(tempfile.gettempdir()) / f"orch-claude-ccusage-{os.getuid()}-{cache_key}.json"
        )
        # Produce the fallback sample whenever desktop is missing/stale so pair-cap
        # calibration is available even if a fresher poll later wins selection.
        if not any(
            c.get("source") == "claude-desktop" and c.get("used_fraction") is not None
            for c in candidates
        ):
            directory = POLL_DIR if poll_dir is None else poll_dir
            start, end = claude_bounds(now, authoritative_end)
            for observation in [polled] + [
                polled_usage("claude", now, data=r)
                for r in read_poll_tail(directory / "claude-usage.ndjson")
            ]:
                if (
                    observation.get("ts") is not None
                    and start <= observation["ts"] <= now
                    and observation.get("used_fraction") is not None
                    and observation.get("period_end") == end
                ):
                    provider.append(
                        {k: observation[k] for k in ("ts", "used_fraction", "period_end")}
                    )
            produced, pair_cap, pair_count = produce_claude_sample(
                now, valid, destination, root, authoritative_end, provider
            )
        # Only a measured, fresh weekly reading may outrank the fallback.
        candidates = [
            c
            for c in candidates
            if c.get("used_fraction") is not None and now - c["ts"] <= CLAUDE_USAGE_MAX_AGE_SECONDS
        ]
    if candidates:
        selected = dict(max(candidates, key=lambda r: r["ts"]))
        selected["poll"] = polled["poll"]
        # Short-window recovery must use its own timestamp when the freshest
        # weekly datum is a rollout/desktop observation.
        if polled["poll"]["fresh"] and polled["short_used_fraction"] is not None:
            selected.update(
                short_used_fraction=polled["short_used_fraction"], short_ts=polled["ts"]
            )
        else:
            selected["short_ts"] = selected["ts"]
        if pool == "codex":
            rollout = next((r for r in candidates if r.get("scan")), {})
            directory = POLL_DIR if poll_dir is None else poll_dir
            historical = [
                polled_usage(pool, now, directory, data=r)
                for r in read_poll_tail(directory / "codex-usage.ndjson")
            ]
            observations = [
                r
                for r in historical + candidates
                if r.get("ts") is not None
                and r.get("used_fraction") is not None
                and r.get("period_end") is not None
            ]
            changes = reset_changes(observations)
            for key in ("reset_events", "reset_signals"):
                selected[key] = sorted(set(changes[key] + rollout.get(key, [])))
            if rollout.get("scan"):
                selected["scan"] = rollout["scan"]
        if desktop_age is not None:
            selected.setdefault("desktop_sample_age_s", desktop_age)
            selected.setdefault("desktop_sample_ts", desktop_ts)
            if selected.get("ts") is not None:
                selected.setdefault("sample_age_s", now - selected["ts"])
        return selected
    cap = calibration.get(f"{pool}_weekly_token_cap")
    cap_source = "calibration-file"
    if pool == "claude":
        if pair_cap is not None:
            # Desktop-pair estimates cannot override a lower valid calibrated cap.
            # Retain pair-derived fallback only when calibration is unavailable.
            if (
                cap is None
                or not isinstance(cap, (int, float))
                or not math.isfinite(cap)
                or cap <= 0
            ):
                cap = pair_cap
                cap_source = "provider-bounded-token-pairs" if provider else "desktop-token-pairs"
            # else: keep the calibrated cap authoritative (even if pair_cap would be lower)
        elif not isinstance(cap, (int, float)) or not math.isfinite(cap) or cap <= 0:
            cap = calibration.get("claude_published_weekly_token_cap")
            cap_source = "plan-published"
        if not isinstance(cap, (int, float)) or not math.isfinite(cap) or cap <= 0:
            cap = None
            cap_source = "unavailable (0 pairs)"
        if produced is not None:
            # Even incomplete local logs must not erase already observed usage.
            # This floor expires at the provider's exact reset boundary. It is a
            # lower bound, not a fresh provider reading or a guarantee about unseen use.
            provider_floor = max((r["used_fraction"] for r in provider), default=0)
            return dict(
                used_fraction=(
                    max(produced["tokens"] / cap if cap else 0, provider_floor)
                    if cap or provider
                    else None
                ),
                ts=produced["ts"],
                source="ccusage-fallback",
                poll=polled["poll"],
                weekly_tokens=produced["tokens"],
                period_start=produced["period_start"],
                period_end=produced["period_end"],
                sample_age_s=now - produced["ts"],
                desktop_sample_age_s=desktop_age,
                desktop_sample_ts=desktop_ts,
                token_cap=cap,
                cap_source=cap_source,
                cap_pair_count=pair_count,
                provider_used_floor=provider_floor,
                provider_sample_ts=max((r["ts"] for r in provider), default=None),
            )
    paths = []
    unreadable = 0
    try:
        for path in snapshots.glob("weekly-*.json"):
            try:
                paths.append((path.stat().st_mtime, path))
            except OSError:
                unreadable += 1
    except OSError:
        unreadable += 1
    if unreadable:
        print(f"FYI weekly snapshot scan: unreadable_files={unreadable}", file=sys.stderr)
    for mtime, path in sorted(paths, key=lambda pair: pair[0], reverse=True):
        rows = weekly_tokens(path, pool)
        if not rows:
            continue
        row = max(rows, key=lambda r: r["period_start"])
        age = now - mtime
        if pool == "claude":
            # Calendar-week buckets cannot stand in for this account's anchored
            # subscription week, and an old snapshot cannot become fresh on read.
            week = claude_bounds(now, authoritative_end)
            if abs(row["period_start"] - week[0]) > 1 or age < 0:
                continue
            return dict(
                used_fraction=row["tokens"] / cap if cap else None,
                ts=mtime,
                source="ccusage-fallback",
                poll=polled["poll"],
                weekly_tokens=row["tokens"],
                period_start=row["period_start"],
                period_end=week[1],
                sample_age_s=age,
                desktop_sample_age_s=desktop_age,
                desktop_sample_ts=desktop_ts,
                token_cap=cap,
                cap_source=cap_source,
                cap_pair_count=pair_count,
            )
        if not isinstance(cap, (int, float)) or cap <= 0:
            return dict(
                used_fraction=None,
                ts=mtime,
                source="ccusage-unscaled:weekly-agent-tokens",
                poll=polled["poll"],
                weekly_tokens=row["tokens"],
                period_start=row["period_start"],
            )
        # Calendar-week aggregates cannot measure a bank-reset-shifted week.
        bounds = pacing.period(
            pool,
            now,
            start=calibration.get("codex_period_start"),
            end=calibration.get("claude_period_end"),
        )
        if bounds is None or abs(row["period_start"] - bounds[0]) > 1:
            continue
        return dict(
            used_fraction=row["tokens"] / cap,
            ts=mtime,
            source="ccusage-calibrated:weekly-agent-tokens",
            poll=polled["poll"],
            weekly_tokens=row["tokens"],
            period_start=row["period_start"],
        )
    if pool == "claude":
        return dict(
            used_fraction=None,
            ts=None,
            source="ccusage-fallback",
            poll=polled["poll"],
            period_end=authoritative_end,
            sample_age_s=None,
            desktop_sample_age_s=desktop_age,
            desktop_sample_ts=desktop_ts,
            token_cap=cap,
            cap_source=cap_source,
            fallback_reason="no Claude-only snapshot aligned to the subscription week",
        )
    return dict(used_fraction=None, ts=None, source="none", poll=polled["poll"])


def usage_snapshot(now: float) -> dict:
    """One pool reading per build, preserving reset-aligned fallback periods."""
    inventory, _ = reset_inventory(RESETS_FILE, now)
    calibration = read_json(CALIBRATION_FILE) or {}
    result = {}
    for pool in ("codex", "claude"):
        times = [
            t
            for entry in inventory.get(pool, [])
            if (t := pacing.timestamp(entry.get("consumed_at"))) is not None and t <= now
        ]
        bounds = pacing.period(
            pool,
            now,
            start=calibration.get("codex_period_start"),
            end=calibration.get("claude_period_end"),
            reset_at=max(times) if times else None,
        )
        aligned = dict(calibration)
        if pool == "codex" and bounds:
            aligned["codex_period_start"] = bounds[0]
        result[pool] = usage(pool, now, aligned, snapshots=SNAPSHOTS, claude_path=CLAUDE_USAGE)
    return result


def calibrate(incidents: list[dict], samples: list[dict], destination: Path) -> tuple[bool, str]:
    evidence = []
    seen = set()
    counts = dict(seen=0, unmatched=0, duplicate=0, no_weekly_tokens=0)
    for incident in incidents:
        if incident.get("agent") != "codex" or incident.get("category") != "quota":
            continue
        counts["seen"] += 1
        ts = pacing.timestamp(incident.get("ts"))
        key = incident.get("incident_id") or incident.get("evidence_hash")
        if key in seen:
            counts["duplicate"] += 1
            continue
        if ts is None or not key:
            counts["unmatched"] += 1
            continue
        seen.add(key)
        extra = incident.get("extra") or {}
        tokens = extra.get("weekly_tokens")
        start = pacing.timestamp(extra.get("period_start"))
        if tokens is None:
            matches = [
                r
                for r in samples
                if r.get("agent") == "codex"
                and r.get("source", "").startswith("ccusage")
                and abs(r.get("ts", 0) - ts) <= pacing.STALE_AFTER_SECONDS
                and r.get("weekly_tokens") is not None
            ]
            if matches:
                sample = min(matches, key=lambda r: abs(r["ts"] - ts))
                tokens, start = sample["weekly_tokens"], sample.get("period_start")
        if not isinstance(tokens, (int, float)) or tokens <= 0 or start is None:
            counts["no_weekly_tokens"] += 1
            counts["unmatched"] += 1
            continue
        evidence.append(dict(incident_id=key, ts=ts, weekly_tokens=tokens, period_start=start))
    if len(evidence) < 2:
        return False, (
            f"calibrate-codex: refuses to write: {len(evidence)} matched quota incidents; "
            + ", ".join(f"{k}={v}" for k, v in counts.items())
            + "; "
            "need at least 2 distinct incidents with agent-specific weekly token projections "
            "and period_start at each incident (shared 5h projection is insufficient)"
        )
    data = read_json(destination) or {}
    data.update(
        codex_weekly_token_cap=statistics.median(r["weekly_tokens"] for r in evidence),
        codex_period_start=max(evidence, key=lambda r: r["ts"])["period_start"],
        evidence=evidence,
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n")
    temporary.replace(destination)
    return True, json.dumps(data, indent=2)


def calibration_misses(
    incidents: list[dict], snapshots: list[dict], *, handoff: Path, calibration_path: Path
) -> list[str]:
    """Correct an optimistic cap only from a fresh pre-incident model observation."""
    calibration = read_json(calibration_path) or {}
    seen = {r.get("incident_id") for r in read_rows(handoff / "pacing-calibration-misses.ndjson")}
    messages = []
    for incident in incidents:
        key = incident.get("incident_id")
        ts = pacing.timestamp(incident.get("ts"))
        pool = incident.get("agent")
        if (
            not key
            or key in seen
            or ts is None
            or pool not in ("codex", "claude")
            or incident.get("category") not in ("quota", "rate_limit", "capacity")
        ):
            continue
        matches = [s for s in snapshots if 0 <= ts - s.get("ts", 0) <= pacing.STALE_AFTER_SECONDS]
        if not matches:
            continue
        snapshot = max(matches, key=lambda s: s["ts"])
        row = (snapshot.get("agents", {}).get(pool) or {}).get("pacing") or {}
        if row.get("state") != "ok" or row.get("stale"):
            continue
        old = calibration.get(f"{pool}_weekly_token_cap")
        used = row.get("used_fraction")
        new = pacing.calibration_miss(old, used) if old is not None and used is not None else None
        miss = dict(
            ts=ts,
            incident_id=key,
            agent=pool,
            event="calibration_miss",
            old_cap=old,
            new_cap=new,
            used_fraction=used,
            source=row.get("source"),
        )
        if new is not None and old is not None and 0 < new < old:
            calibration[f"{pool}_weekly_token_cap"] = new
            calibration.setdefault("calibration_misses", []).append(miss)
            temp = calibration_path.with_suffix(".tmp")
            temp.write_text(json.dumps(calibration, indent=2) + "\n")
            temp.replace(calibration_path)
        append_rows(handoff / "pacing-calibration-misses.ndjson", [miss])
        seen.add(key)
        messages.append(
            f"FYI {pool}: calibration miss at {ts:.0f}; cap={old} → {new}; "
            "unmeasured correction needs a calibrated cap and observed spend"
            if new is None
            else f"FYI {pool}: calibration miss at {ts:.0f}; cap={old} → {new}"
        )
    return messages


def integrate(
    agents: dict,
    *,
    now: float,
    handoff: Path,
    record: bool = False,
    usage_data: dict | None = None,
    previous: dict | None = None,
) -> list[str]:
    inventory, messages = reset_inventory(RESETS_FILE, now)
    calibration = read_json(CALIBRATION_FILE) or {}
    samples_path = handoff / "pacing-usage-samples.ndjson"
    samples = read_rows(samples_path)
    incidents = read_rows(handoff / "rate-limit-incidents.ndjson")
    if record:
        messages.extend(
            calibration_misses(
                incidents,
                [
                    r
                    for r in read_rows(handoff / "capacity-ledger.ndjson")
                    if r.get("event") == "pacing_snapshot"
                ],
                handoff=handoff,
                calibration_path=CALIBRATION_FILE,
            )
        )
        calibration = read_json(CALIBRATION_FILE) or {}
    previous = previous if previous is not None else (read_json(handoff / "capacity.json") or {})
    previous_agents = previous.get("agents", {})
    new_samples = []
    for pool in ("codex", "claude"):
        entries = inventory.get(pool)
        reset_times = [
            t
            for e in entries or []
            if (t := pacing.timestamp(e.get("consumed_at"))) is not None and t <= now
        ]
        reset_at = max(reset_times) if reset_times else None
        bounds = pacing.period(
            pool,
            now,
            start=calibration.get("codex_period_start"),
            reset_at=reset_at,
            end=calibration.get("claude_period_end"),
        )
        source_calibration = dict(calibration)
        if pool == "codex" and bounds:
            source_calibration["codex_period_start"] = bounds[0]
        datum = (
            dict(usage_data[pool])
            if usage_data is not None
            else usage(
                pool,
                now,
                source_calibration,
                snapshots=SNAPSHOTS,
                claude_path=CLAUDE_USAGE,
                handoff=handoff,
            )
        )
        poll = datum.get("poll") or polled_usage(pool, now)["poll"]
        datum["poll"] = poll
        messages.extend(poller_health(pool, poll))
        if pool == "claude":
            for bucket in poll.get("weekly_buckets", []):
                messages.append(
                    f"FYI claude weekly bucket {bucket['label']}: "
                    f"u={bucket['used_fraction']} T1={bucket['period_end']}"
                )
                if (
                    bucket["used_fraction"] is not None
                    and poll.get("all_models_used_fraction") is not None
                    and bucket["used_fraction"] > poll["all_models_used_fraction"]
                ):
                    messages.append(
                        f"FYI claude: {bucket['label']} weekly usage higher than "
                        "all models; informational (dispatch uses Sonnet)"
                    )
        elif poll.get("fresh"):
            hand_count = len(pacing.active_resets(entries, now)) if entries is not None else None
            entries = poll.get("resets")
            messages.append(
                f"FYI codex resets: poll={poll.get('resets_available')} "
                f"hand file={hand_count if hand_count is not None else 'unknown'}; "
                "using fresh poll; expiries=" + str([e["expires"] for e in entries or []])
            )
        # A recording tick can lower the calibrated cap before integration.
        # Allow a newly lower calibrated cap to reduce desktop-token-pairs token_cap.
        if datum.get("source", "").startswith("ccusage-calibrated") or (
            datum.get("source") == "ccusage-fallback" and datum.get("token_cap") is not None
        ):
            cap = source_calibration.get(f"{pool}_weekly_token_cap")
            if isinstance(cap, (int, float)) and math.isfinite(cap) and cap > 0:
                if datum.get("token_cap") is not None:
                    cap = min(cap, datum["token_cap"])
                    datum["token_cap"] = cap
                if datum.get("weekly_tokens") is not None:
                    datum["used_fraction"] = max(
                        datum["weekly_tokens"] / cap, datum.get("provider_used_floor", 0)
                    )
        if datum.get("scan"):
            messages.append(
                "FYI codex rollout scan: " + ", ".join(f"{k}={v}" for k, v in datum["scan"].items())
            )
        if pool == "codex" and datum.get("period_end") is not None:
            messages.extend(consume_detected_resets(inventory, datum, now=now, record=record))
        if datum.get("period_end") is not None:
            bounds = (datum["period_end"] - pacing.PERIOD_SECONDS, datum["period_end"])
        start, end = bounds if bounds else (None, None)
        if bounds and datum.get("ts") is not None and (datum["ts"] < bounds[0] or now >= bounds[1]):
            datum["used_fraction"] = None
        exhausted: list[float] = []
        if bounds:
            start, end = bounds
            exhausted = [
                t
                for r in incidents
                if r.get("agent") == pool
                and r.get("category") in ("quota", "rate_limit", "capacity")
                and (t := pacing.timestamp(r.get("ts"))) is not None
                and start <= t <= now
                and (reset_at is None or t > reset_at)
            ]
            exhausted += [
                r["ts"]
                for r in samples
                if r.get("agent") == pool
                and r.get("ts") is not None
                and start <= r["ts"] <= now
                and r.get("used_fraction") is not None
                and r["used_fraction"] >= 1
                # An estimate cannot write its own exhaustion latch; only a provider reading can.
                and not pacing.is_estimate(r.get("source"))
                and (reset_at is None or r["ts"] > reset_at)
            ]
        sample = dict(agent=pool, recorded_at=now, **datum)
        sample.setdefault("period_start", start)
        pool_samples = [r for r in samples if r.get("agent") == pool and r.get("ts") is not None]
        if datum["ts"] is not None and now - datum["ts"] <= pacing.usage_max_age(pool):
            # Fresh percent observations sampled on ticks measure flat spend too;
            # source_ts retains the app observation time so freshness cannot be forged.
            sample.update(source_ts=datum["ts"], ts=now)
            pool_samples.append(sample)
        new_samples.append(sample)
        prior = (previous_agents.get(pool) or {}).get("pacing") or {}
        prior_diagnostics = (previous_agents.get(pool) or {}).get("pacing_diagnostics") or {}
        history = prior_diagnostics.get("weight_history") or {
            "period_start": prior.get("period_start"),
            "period_end": prior.get("period_end"),
            "reset_at": reset_at if (prior.get("ts") or 0) >= (reset_at or 0) else None,
        }
        # Missing measurements are not reset events. Retain both the last weight
        # and its boundaries through repeated stale/unmeasured rows; expire only
        # when an observed period or reset actually changes.
        same_history = (
            (start is None or history.get("period_start") == start)
            and (end is None or history.get("period_end") == end)
            and (reset_at is None or history.get("reset_at") == reset_at)
        )
        # Missing inventory cannot undo an observed reset. Preserve its boundary
        # for both burn clipping and weight carry without altering reset accounting.
        history_reset_at = reset_at if reset_at is not None else history.get("reset_at")
        if history_reset_at is not None:
            pool_samples = [r for r in pool_samples if r["ts"] >= history_reset_at]
        prior_weight = prior.get("routing_weight")
        if prior_weight is None:
            prior_weight = prior_diagnostics.get("previous_routing_weight")
        row = pacing.evaluate(
            pool,
            now=now,
            period_start=start,
            period_end=end,
            resets=entries,
            samples=pool_samples,
            exhausted_at=max(exhausted) if exhausted else None,
            previous_state=prior.get("state"),
            previous_weight=prior_weight if same_history else None,
            source_ts=datum["ts"],
            used_fraction=datum["used_fraction"],
            source=datum["source"],
        )
        if pacing.is_estimate(datum.get("source")) and not poll.get("fresh"):
            # Name the cause beside the decision: the estimate is in use because the provider poll is stale.
            age = poll.get("age")
            row["reason"] += (
                f"; provider poll stale {age / 3600:.1f}h"
                if age is not None
                else "; no provider poll"
            ) + "; drain: a successful provider poll (re-login if logged out)"
        for key in (
            "desktop_sample_ts",
            "token_cap",
            "cap_source",
            "cap_pair_count",
            "provider_used_floor",
            "provider_sample_ts",
            "fallback_reason",
        ):
            if key in datum:
                row[key] = datum[key]
        # Infrastructure/auth/explicit shed markers remain authoritative.
        agent = agents[pool]
        ranks = {"ok": 0, "warn": 1, "shed": 2}
        if row["state"] in ranks and agent["state"] in ranks:
            agent["state"] = max((agent["state"], row["state"]), key=lambda state: ranks[state])
        # Report-only diagnostics must not become route-export semantic changes.
        # The exporter intentionally copies only the agent's stable pacing block.
        agent["pacing_diagnostics"] = {
            key: row.pop(key)
            for key in (
                "span_h",
                "confidence",
                "effective_projected_fraction",
                "previous_routing_weight",
                "capacity_budget",
                "n_usable",
                "sustainable_rate_per_hour",
                "burn_short_per_hour",
                "burn_period_per_hour",
                "burn_effective_per_hour",
                "target_routing_weight",
            )
        }
        agent["pacing_diagnostics"]["weight_history"] = {
            "period_start": start if start is not None else history.get("period_start"),
            "period_end": end if end is not None else history.get("period_end"),
            "reset_at": history_reset_at,
        }
        row["measurement"] = (
            "measured"
            if datum.get("used_fraction") is not None and not row.get("stale") and bounds
            else "unknown"
        )
        row["reset_expiries"] = (
            [e["expires"] for e in pacing.active_resets(entries, now)]
            if entries is not None
            else None
        )
        agent["pacing"] = row
        agent["reason"] += f"; pacing.state={row['state']}; " + row["reason"]
        messages.extend(row["fyi"])
    if record:
        append_rows(samples_path, new_samples)
        append_rows(
            handoff / "capacity-ledger.ndjson",
            [
                dict(
                    ts=now,
                    event="pacing_snapshot",
                    agents={
                        k: dict(
                            state=v["state"],
                            pacing=v.get("pacing"),
                            pacing_diagnostics=v.get("pacing_diagnostics"),
                        )
                        for k, v in agents.items()
                    },
                )
            ],
        )
    return messages


def report(
    handoff: Path, *, now: float, current: dict | None = None, previous: dict | None = None
) -> str:
    snapshots = pacing_snapshots(handoff, now)
    previous = previous if previous is not None else (read_json(handoff / "capacity.json") or {})
    current = current if current is not None else previous
    lines = [
        "Weekly pacing check: python3 src/capacity.py pacing-report",
        "Evidence class: usage store + rate-limit ledger (dispatch share: capacity-ledger dispatch starts)",
    ]
    lines.extend(current.get("pacing_fyi", []))
    if not any(line.startswith("POLLER ") for line in lines):
        for pool in ("codex", "claude"):
            lines.extend(poller_health(pool, polled_usage(pool, now)["poll"]))

    def measured(value):
        return "unmeasured" if value is None else value

    for pool in ("codex", "claude"):
        agent = current.get("agents", {}).get(pool) or {}
        row = {**(agent.get("pacing") or {}), **(agent.get("pacing_diagnostics") or {})}
        routed_agent = previous.get("agents", {}).get(pool) or {}
        routed_row = routed_agent.get("pacing") or {}
        routed_weight = routed_row.get("routing_weight")
        report_weight = row.get("routing_weight")
        tick_ts = previous.get("generated_at")
        tick_age = "unmeasured" if tick_ts is None else f"{now - tick_ts:.0f}s"
        routed = "unmeasured" if routed_weight is None else f"{routed_weight:.3f}"
        computed = "unmeasured" if report_weight is None else f"{report_weight:.3f}"
        prior_weight = row.get("previous_routing_weight")
        persisted_prior = routed_weight
        if persisted_prior is None:
            persisted_prior = (routed_agent.get("pacing_diagnostics") or {}).get(
                "previous_routing_weight"
            )
        hypothetical = persisted_prior is None and prior_weight is not None
        prior = "unmeasured" if hypothetical or prior_weight is None else f"{prior_weight:.3f}"
        step_note = " (hypothetical step from an unpersisted default)" if hypothetical else ""
        difference = ""
        if routed_weight is not None and report_weight is not None:
            delta = report_weight - routed_weight
            # Ignore binary float noise at the strict 0.01 display boundary.
            if round(abs(delta), 12) > 0.01:
                difference = f" weight_delta={delta:+.3f}"
        shed_note = (
            "; shed: weight is informational; router uses the state tier "
            "(shed pools only when no ok/warn pool can take the task)"
            if "shed" in (agent.get("state"), row.get("state"), routed_agent.get("state"))
            else ""
        )
        source_detail = ""
        if pool == "claude":
            age = now - row["ts"] if row.get("ts") is not None else None
            desktop_ts = row.get("desktop_sample_ts")
            desktop_age = int(now - desktop_ts) if desktop_ts is not None else "unknown"
            source_detail = (
                f"sample_age_s={int(age) if age is not None else 'unknown'} "
                f"desktop_sample_age_s={desktop_age} "
            )
            if row.get("source") == "ccusage-fallback":
                source_detail += (
                    f"cap: {row.get('token_cap') if row.get('token_cap') is not None else 'unavailable (0 pairs)'} "
                    f"pairs={row.get('cap_pair_count', 0)} "
                    f"token_cap={measured(row.get('token_cap'))} "
                    f"cap_source={row.get('cap_source', 'unknown')} "
                    f"fallback_reason={row.get('fallback_reason', 'desktop missing, invalid or stale')} "
                )
                if row.get("provider_sample_ts") is not None:
                    source_detail += (
                        f"provider_used_floor={measured(row.get('provider_used_floor'))} "
                        f"provider_sample_age_s={int(now - row['provider_sample_ts'])} "
                    )
        lines.append(
            f"pool {pool}: u={measured(row.get('used_fraction'))} "
            f"ũ={measured(row.get('projected_fraction'))} "
            f"ũ_eff={measured(row.get('effective_projected_fraction'))} "
            f"span_h={measured(row.get('span_h'))} c={measured(row.get('confidence'))} "
            f"C={measured(row.get('capacity_budget'))} n_usable={measured(row.get('n_usable'))} "
            f"s={measured(row.get('sustainable_rate_per_hour'))} "
            f"ḃ_short={measured(row.get('burn_short_per_hour'))} "
            f"ḃ_period={measured(row.get('burn_period_per_hour'))} "
            f"ḃ_eff={measured(row.get('burn_effective_per_hour'))} "
            f"w_p_target={measured(row.get('target_routing_weight'))} "
            f"state={row.get('state', 'unknown')} "
            f"pacing={row.get('measurement', 'unknown')} "
            f"routed_weight={routed} (tick ts={measured(tick_ts)}, age={tick_age}) "
            f"report_weight={computed}{difference} "
            f"w_p_prev→w_p={prior}→{computed}{step_note} "
            f"resets={row.get('resets_available') if row.get('resets_available') is not None else 'unknown'} source={row.get('source', 'none')} "
            f"{source_detail}"
            f"T1={row.get('period_end')} reset_expiries={row.get('reset_expiries')} "
            f"ts={row.get('ts')} stale={row.get('ts') is not None and now - row['ts'] > pacing.usage_max_age(pool)}; "
            f"{row.get('reason', 'usage unmeasured; clears on fresh usage/period sample')}{shed_note}"
        )
        final = final_usage(snapshots, pool, now)
        if final is not None:
            lines.append(
                f"1 {pool}: u(T1)={final['u']:.3f} bounds=[{final['lo']:.3f},{final['hi']:.3f}] "
                f"{'PASS' if final['passed'] else 'FAIL'} T1={final['period_end']} [usage store + rate-limit ledger]"
            )
        else:
            lines.append(
                f"1 {pool}: unmeasured — would need a fresh usage sample at completed T1 "
                "[usage store + rate-limit ledger]"
            )
    lines.extend(period_results(handoff, snapshots, now)["lines"])
    return "\n".join(lines)


def pacing_snapshots(handoff: Path, now: float) -> list[dict]:
    snapshots = [
        r
        for r in read_rows(handoff / "capacity-ledger.ndjson")
        if r.get("event") == "pacing_snapshot" and r.get("ts", now + 1) <= now
    ]
    snapshots.sort(key=lambda r: r["ts"])
    return snapshots


PERIOD_BOUNDARY_JITTER_SECONDS = pacing.TICK_SECONDS


def source_confirmed_periods(
    snapshots: list[dict], pool: str, now: float | None
) -> list[tuple[float, float]]:
    """Pool periods with both boundaries present, optionally restricted to completed periods."""
    periods: list[tuple[float, float]] = []
    for snap in snapshots:
        p = (snap.get("agents", {}).get(pool) or {}).get("pacing") or {}
        begin, end = p.get("period_start"), p.get("period_end")
        if begin is not None and end is not None and (now is None or end <= now):
            periods.append((float(begin), float(end)))
    return periods


def latest_completed_period_end(snapshots: list[dict], pool: str, now: float) -> float | None:
    periods = source_confirmed_periods(snapshots, pool, now)
    if not periods:
        return None
    return max(p[1] for p in periods)


def final_usage(snapshots: list[dict], pool: str, now: float) -> dict | None:
    """Pass number 1 for one pool: u at the latest completed T1, or None when unmeasured."""
    periods = source_confirmed_periods(snapshots, pool, now)
    if not periods:
        return None
    target_start, target_end = max(periods, key=lambda p: p[1])
    # pacing_snapshot rows are hourly; the last row before T1 can be up to one tick earlier (#1045).
    # An eligible observation must belong to the selected period: both boundaries match within
    # provider epoch-jitter tolerance (Codex ±1s, Claude ±60s across polls/fallbacks) and the
    # snapshot falls within its completed period, within the hourly freshness allowance of T1.
    # A fresher row from the next period never substitutes for a missing same-period row.
    t1_max_age = max(pacing.usage_max_age(pool), pacing.SNAPSHOT_STALE_AFTER_SECONDS)
    candidates: list[tuple[float, float, float, dict]] = []
    # Usage never falls inside a period and is capped at 1.0, so a fresh in-period reading of an
    # EXHAUSTED pool already fixes u(T1)=1.0 however long before T1 it was taken. Without this the
    # pool that ran out early is the one pass 1 cannot read: on 2026-12-10 codex sat at u=1.0 for
    # 19 hours, its last two pre-T1 polls were stale, and the period read "unmeasured".
    exhausted: list[tuple[float, float, float, dict]] = []
    for snap in snapshots:
        p = (snap.get("agents", {}).get(pool) or {}).get("pacing") or {}
        begin, end = p.get("period_start"), p.get("period_end")
        if begin is None or end is None:
            continue
        begin_f, end_f = float(begin), float(end)
        if end_f > now:
            continue
        if (
            abs(begin_f - target_start) > PERIOD_BOUNDARY_JITTER_SECONDS
            or abs(end_f - target_end) > PERIOD_BOUNDARY_JITTER_SECONDS
        ):
            continue
        ts = float(snap["ts"])
        if not begin_f <= ts <= end_f:
            continue
        if p.get("used_fraction") is None or p.get("stale"):
            continue
        if 0 <= end_f - ts <= t1_max_age:
            candidates.append((ts, begin_f, end_f, p))
        elif float(p["used_fraction"]) >= 1.0:
            exhausted.append((ts, begin_f, end_f, p))
    if not candidates:
        candidates = exhausted
    if not candidates:
        return None
    observation_ts, period_start, period_end, final = max(candidates, key=lambda row: row[0])
    lo, hi = pacing.pass_bounds(final["effective_reserve"])
    u = final["used_fraction"]
    return {
        "u": u,
        "lo": lo,
        "hi": hi,
        "passed": lo <= u <= hi,
        "period_start": period_start,
        "period_end": period_end,
        "observation_ts": observation_ts,
        "effective_reserve": final["effective_reserve"],
    }


SHORT_WINDOW_SECONDS = (
    5 * 3600
)  # a codex/claude session window; an exhausted one is carried at most this long


def valid_polls(pool: str, now: float) -> list[dict]:
    """Every valid usage poll of POOL (history plus latest), oldest first, as `polled_usage` reads it."""
    rows = read_rows(POLL_DIR / f"{pool}-usage.ndjson")
    latest = read_json(POLL_DIR / f"{pool}-usage.json")
    if isinstance(latest, dict):
        rows.append(latest)
    data = [polled_usage(pool, now, data=row) for row in rows]
    unique = {d["ts"]: d for d in data if d["poll"]["valid"] and d["ts"] is not None}
    return [unique[t] for t in sorted(unique)]


def pool_state_at(pool: str, ts: float, snapshots: list[dict], polls: list[dict]) -> str | None:
    """POOL's state at an incident: measured, carried as exhausted, or None (cannot be judged).

    Measured ('ok' | 'warn' | 'shed'): a valid poll within the stale allowance and a fresh snapshot say so.
    'exhausted': the last valid poll before TS showed the pool at capacity (weekly window used up and not reset
    by TS, or the session window used up within its length). A poll gap then hides nothing: the pool could not
    have been ok. Owner 2026-11-18: an account out of capacity is often left closed until it resets, so its
    poll stops; both long codex gaps in 11-06..11-13 began and ended at 100% with rate_limit_reached.
    None: the poll was missing or stale while the pool was NOT known to be exhausted (e.g. 11-09: the codex poll
    failed for 22 h at 63% used); an incident there cannot be judged and keeps the period unmeasured.
    """
    index = bisect_right([d["ts"] for d in polls], ts) - 1
    last = polls[index] if index >= 0 else None
    if last is None:
        return None
    if ts - last["ts"] <= pacing.STALE_AFTER_SECONDS:
        state = ((observed_agents(snapshots, ts) or {}).get(pool) or {}).get("state")
        if state in ("ok", "warn", "shed"):
            return state
    weekly = (last.get("used_fraction") or 0) >= 1.0 and (last.get("period_end") or 0) > ts
    session = (last.get("short_used_fraction") or 0) >= 1.0 and ts - last[
        "ts"
    ] <= SHORT_WINDOW_SECONDS
    return "exhausted" if weekly or session else None


# Owner 2026-12-10: pass 3 grades a pool's own warn and shed hours apart, each against its own ok hours.
PASS3_SHARE_REPORT_KEY = "constrained_pool_share_halved"
SHARE_CONSTRAINED_STATES = ("warn", "shed")
_PASS3_GRADED_STATES = ("ok",) + SHARE_CONSTRAINED_STATES
# The pool's pacing row read ok or warn while its merged capacity state was shed: an infrastructure hold (a
# capacity-shed marker, an auth or quota incident) the router honours whatever pacing says (router._pacing_choice
# keeps merged-shed seats out of `non_shed`; dispatcher.shed_hold refuses a by-name offload). Those hours say
# nothing about pacing, so pass 3 grades them in no state and counts them apart from "unclassified" (the state
# is known). Measured 2026-12-26 (#1045): 1,312 of codex's 3,143 pacing-ok dispatches over 16 days fell in
# such hours with 2 to codex; in the graded window its own-ok share read 0.016 with them and 0.188 without.
PASS3_HELD = "held"


def pass3_pool_state(agents: dict, pool: str, dispatch_ts: float) -> str | None:
    """The pool's pacing state in force at the dispatch time, or PASS3_HELD when infrastructure held it.

    capacity.build merges infrastructure shed into agents[pool].state; pass 3 grades the pacing row recorded
    on each pacing_snapshot (#1045), except that a pacing ok/warn hour the merged state shows shed was not
    pacing's to steer and reads PASS3_HELD.
    """
    block = agents.get(pool) or {}
    pace = block.get("pacing", {})
    if not isinstance(pace, dict):
        return None  # pacing_snapshot writes null when the pool has no pacing reading.
    period_end = pacing.timestamp(pace.get("period_end"))
    if period_end is not None and dispatch_ts >= period_end:
        return None  # The old pacing state expires at reset, even while the snapshot is fresh.
    # Older snapshots omitted the nested state. An explicit null or unknown is unclassified.
    state = pace.get("state", block.get("state"))
    if state not in _PASS3_GRADED_STATES:
        return None
    if state != "shed" and block.get("state") == "shed":
        return PASS3_HELD
    return state


def share_drain(n: int, m: int, floor: int, periods_used: int = 1) -> str:
    """What would clear a pass-3 side short of the floor, at the observed dispatch rate.

    Latched-gate runtime rule: print the blocking and the drainable quantity together. Measured
    2026-12-10: both-ok had ~23 dispatches a period against a floor of 100 while the reason read only
    "fewer than 100"; the owner then pooled the window over up to pacing.SHARE_POOL_PERIODS periods.
    """
    short = min(n, m)
    if short == 0:
        return (
            f"short side had 0 dispatches in {periods_used} period(s), so no rate reaches the floor"
        )
    needed = math.ceil(floor * periods_used / short)
    if needed <= pacing.SHARE_POOL_PERIODS:
        return f"at this rate the floor needs {needed} periods, within the {pacing.SHARE_POOL_PERIODS}-period pool"
    return (
        f"at this rate the short side needs {needed} periods to reach the floor "
        f"and the pool is {pacing.SHARE_POOL_PERIODS}: unreachable"
    )


def period_results(handoff: Path, snapshots: list[dict], now: float) -> dict:
    """Pass 2 over the latest completed period and pass 3 over each pool's completed periods.

    `incidents`/`share` carry a measured value or None; None is unmeasured, never zero.
    """
    lines: list[str] = []
    out: dict = {"lines": lines, "incidents": None, "share": None, "period": None}
    # Coverage gaps prevent a missing incident/dispatch baseline from becoming a measured zero.
    incidents = read_rows(handoff / "rate-limit-incidents.ndjson")
    events = read_rows(handoff / "capacity-ledger.ndjson")
    starts = [
        r for r in events if r.get("event") == "start" and r.get("agent") and r.get("count", 0) > 0
    ]

    def observed(ts):
        return observed_agents(snapshots, ts)

    periods_by_pool = {
        pool: source_confirmed_periods(snapshots, pool, None) for pool in pacing.PACING_POOLS
    }
    periods = [
        period
        for pool_periods in periods_by_pool.values()
        for period in pool_periods
        if period[1] <= now
    ]
    if not periods:
        lines += [
            f"2: unmeasured — would need completed-period snapshots and rate-limit ledger coverage; coverage=0/unknown ticks; longest poll gap=unknown/1800s allowance; observed incidents={len(incidents)} [usage store + rate-limit ledger]",
            f"3: unmeasured — would need dispatches in both codex ok and warn/shed hours; coverage=0/unknown ticks; longest poll gap=unknown/1800s allowance; observed dispatches={len(starts)} [usage store + rate-limit ledger]",
        ]
        return out
    start, end = max(periods, key=lambda p: p[1])
    out["period"] = (start, end)
    # Pass 2 is about the pacing pools (owner decision 2026-11-24): another agent's outage, such as vibe's spend cap,
    # is not a pacing failure and is reported beside the line instead.
    in_period = [r for r in incidents if start <= (pacing.timestamp(r.get("ts")) or 0) < end]
    relevant = [r for r in in_period if r.get("agent") in pacing.PACING_POOLS]
    excluded = collections.Counter(str(r.get("agent")) for r in in_period if r not in relevant)
    stats: dict = {}
    covered, expected = poll_coverage(start, end, now=now, snapshots=snapshots, stats=stats)
    coverage_text = (
        f"coverage={covered}/{expected} ticks (poll ticks={pacing.POLL_TICK_SECONDS}s); "
        f"longest poll gap={stats['longest_gap']:.0f}s/"
        f"{pacing.STALE_AFTER_SECONDS}s allowance; uncovered={expected - covered} slots; "
        "drain: valid polls and fresh capacity snapshots throughout a completed period"
    )
    # Judge each incident (owner 2026-11-18): a poll gap matters only if an incident falls in it. Before, one
    # 37-minute codex gap (11-17) voided the whole week, and G2 read "unmeasured" for 31 days.
    polls = {pool: valid_polls(pool, now) for pool in ("codex", "claude")}
    judged: list[dict] = []
    unjudged: list[dict] = []
    for r in relevant:
        at = pacing.timestamp(r["ts"])
        if at is None:  # `relevant` already holds only timestamped rows; kept for the type checker
            continue
        states = {
            pool: pool_state_at(pool, at, snapshots, polls[pool])
            for pool in ("codex", "claude")
            if pool != r.get("agent")
        }
        (unjudged if any(v is None for v in states.values()) else judged).append(states)
    violations = sum(any(v == "ok" for v in states.values()) for states in judged)
    carried = sum(any(v == "exhausted" for v in states.values()) for states in judged)
    judged_text = f"incidents judged {len(judged)}/{len(relevant)} (other pool carried as exhausted in {carried})"
    if excluded:
        judged_text += " ; non-pacing incidents not counted: " + ", ".join(
            f"{agent} {n}" for agent, n in sorted(excluded.items())
        )
    ledger = (handoff / "rate-limit-incidents.ndjson").exists()
    if ledger and not unjudged:
        out["incidents"] = violations
        lines.append(
            f"2: {violations} incidents while another pool ok; {judged_text}; {coverage_text}; "
            f"{'PASS' if violations == 0 else 'FAIL'} [usage store + rate-limit ledger]"
        )
    elif ledger and violations:
        # The target is zero: judged violations already fail it, whatever the unjudged incidents were.
        # Reporting "unmeasured" here would hide a known FAIL (latched-gate check, question 4).
        out["incidents"] = violations
        lines.append(
            f"2: at least {violations} incidents while another pool ok ({len(unjudged)} more could not be "
            f"judged); {judged_text}; {coverage_text}; FAIL [usage store + rate-limit ledger]"
        )
    else:
        lines.append(
            f"2: unmeasured — {len(unjudged)} incident(s) fell where another pool's state is unknown "
            f"(poll missing while not exhausted); {judged_text}; observed violations={violations}; "
            f"{coverage_text} [usage store + rate-limit ledger]"
        )
    # Pass 3 (owner decisions 2026-12-10 ~14:50Z, superseding the both-ok form of 2026-11-24 / Orchestrator#1045):
    # for EACH pacing pool, its dispatch share in its OWN warn hours and in its OWN shed hours must each be at most
    # 1/PASS_SHARE_MULTIPLIER of its share in its OWN ok hours, whatever the other pacing pool's state. The both-ok
    # form needed hours when both pacing pools were ok; 11-26..12-10 had 23 such dispatches of 4,679 (0.5%), while
    # the non-pacing agents took 70% of all dispatches, so some alternative existed in every hour. Warn and shed are
    # graded apart because they did different things that fortnight: shed cut codex 0.425->0.002 and claude
    # 0.066->0.005, warn left codex at 0.380 and claude at 0.110 (owner: warn should steer; it stays graded).
    # Each cell needs SHARE_MIN_DISPATCHES on both sides; per pool the window widens backwards over the k latest
    # completed periods (k <= SHARE_POOL_PERIODS) until every cell with dispatches reaches it. A pool's dispatches
    # whose own state is unknown are excluded up to SHARE_UNCLASSIFIED_MAX and printed; above it the pool is
    # unmeasured. A graded FAIL fails the pass whatever else is unmeasured; PASS needs every cell graded.
    # A peer's reset can occur while this pool's period is still in progress.
    share_periods: dict[str, list[tuple[float, float]]] = {}
    for pool, observed_periods in periods_by_pool.items():
        pool_periods = set(observed_periods)
        windows: list[tuple[float, float]] = []
        scheduled_ends: list[float] = []
        for begin, finish in sorted(pool_periods, key=lambda period: (-period[1], period[0])):
            # A later snapshot can establish that the reset happened before the old scheduled end.
            # Starts between that reset and the first new snapshot belong to the new period.
            actual_end = min(
                (
                    later_begin
                    for later_begin, later_end in pool_periods
                    if begin < later_begin < finish
                    and later_end > finish + PERIOD_BOUNDARY_JITTER_SECONDS
                ),
                default=finish,
            )
            if actual_end > now or any(
                abs(finish - other) <= PERIOD_BOUNDARY_JITTER_SECONDS for other in scheduled_ends
            ):
                continue
            windows.append((begin, actual_end))
            scheduled_ends.append(finish)
            if len(windows) == pacing.SHARE_POOL_PERIODS:
                break
        share_periods[pool] = windows
    earliest = min(begin for windows in share_periods.values() for begin, _ in windows)
    latest = max(
        (finish for windows in share_periods.values() for _, finish in windows), default=end
    )
    floor = pacing.SHARE_MIN_DISPATCHES
    graded_states = _PASS3_GRADED_STATES
    starts_by_pool: dict[str, list[tuple[float, str, str | None]]] = {
        pool: [] for pool in share_periods
    }
    for event in starts:
        ts = pacing.timestamp(event.get("ts"))
        if ts is None or not earliest <= ts < latest:
            continue
        agents = observed(ts) or {}
        for pool, pool_starts in starts_by_pool.items():
            pool_starts.append((ts, event["agent"], pass3_pool_state(agents, pool, ts)))

    def count(pool: str, windows: list[tuple[float, float]]) -> tuple[dict, int, int, int]:
        """{state: [dispatches to POOL, all dispatches]} in POOL's own state, plus (unclassified, total, held).

        Held dispatches are outside `total`: their state is known, so they never count toward the unclassified
        allowance."""
        sides = {state: [0, 0] for state in graded_states}
        omitted = total = held = 0
        for ts, agent, state in starts_by_pool[pool]:
            if not any(begin <= ts < finish for begin, finish in windows):
                continue
            if state == PASS3_HELD:
                held += 1
                continue
            total += 1
            if state is None or state not in sides:
                omitted += 1
                continue
            sides[state][0] += int(agent == pool)
            sides[state][1] += 1
        return sides, omitted, total, held

    parts: list[str] = []
    cells: dict[str, bool | None] = {}
    for pool, windows in share_periods.items():
        if not windows:
            cells[pool] = None
            parts.append(f"{pool} unmeasured (no completed pool periods)")
            continue
        counted = [count(pool, windows[:k]) for k in range(1, len(windows) + 1)]
        whole = counted[-1][0]
        present = [s for s in SHARE_CONSTRAINED_STATES if whole[s][1]]
        k_used = len(counted)
        for k, (sides, omitted, total, _held) in enumerate(counted, 1):
            # the smallest window where every cell with dispatches reaches the floor and the unclassified share
            # is within its allowance (a wider window dilutes a short unclassified burst)
            if all(sides["ok"][1] >= floor and sides[s][1] >= floor for s in present) and not (
                total and omitted / total > pacing.SHARE_UNCLASSIFIED_MAX
            ):
                k_used = k
                break
        sides, omitted, total, held = counted[k_used - 1]
        a, n = sides["ok"]
        text = [f"{pool} ok {a}/{n}" + (f"={a / n:.3f}" if n else "")]
        scope = f" [over {k_used} period{'s' if k_used != 1 else ''}"
        scope += f", {omitted}/{total} unclassified excluded" if omitted else ""
        scope += f", {held} held by infrastructure shed excluded" if held else ""
        scope += "]"
        if total and omitted / total > pacing.SHARE_UNCLASSIFIED_MAX:
            cells[f"{pool}"] = None
            parts.append(
                f"{text[0]} unmeasured (unclassified over {pacing.SHARE_UNCLASSIFIED_MAX:.0%}){scope}"
            )
            continue
        for state in SHARE_CONSTRAINED_STATES:
            b, m = sides[state]
            if not m:
                # no dispatch in that state in the window: nothing to grade (the pool was never in it while work went out)
                text.append(f"{state} none")
                continue
            cell = f"{state} {b}/{m}"
            if n < floor or m < floor:
                cells[f"{pool}/{state}"] = None
                text.append(
                    f"{cell} unmeasured (fewer than {floor} on a side; {share_drain(n, m, floor, k_used)})"
                )
            elif a == 0 and b == 0:
                # zero share on both sides is never a vacuous PASS (docs/capacity-pacing.md)
                cells[f"{pool}/{state}"] = None
                text.append(f"{cell} unmeasured (zero share on both sides)")
            else:
                passed = b / m <= (a / n) / pacing.PASS_SHARE_MULTIPLIER
                cells[f"{pool}/{state}"] = passed
                text.append(f"{cell}={b / m:.3f} {'PASS' if passed else 'FAIL'}")
        parts.append("; ".join(text) + scope)
    graded = {cell: v for cell, v in cells.items() if v is not None}
    unmeasured = [cell for cell, v in cells.items() if v is None]
    target = (
        f"target: own warn and shed share each <=1/{pacing.PASS_SHARE_MULTIPLIER} of own ok share"
    )
    if graded and (not all(graded.values()) or not unmeasured):
        passed = all(graded.values())
        out["share"] = {"pools": graded, "passed": passed}
        lines.append(
            f"3: {'PASS' if passed else 'FAIL'} ({target}): {' | '.join(parts)}; {coverage_text} "
            "[usage store + rate-limit ledger]"
        )
    else:
        why = (
            f"{len(unmeasured)} cell(s) unmeasured ({', '.join(unmeasured)})"
            if unmeasured
            else "no pool had dispatches in a warn or shed hour"
        )
        lines.append(
            f"3: unmeasured — {why} in completed pool periods ({target}): {' | '.join(parts)}; "
            f"{coverage_text} [usage store + rate-limit ledger]"
        )
    return out


PASS_EVIDENCE = "usage store + rate-limit ledger"


# Owner 2026-12-10 12:15Z: pass 1 grades the usage the PACER dispatches; total pool usage stays FYI. Most of each
# pool's spend is not the pacer's (measured that day: 9.5% of claude's and 11.8% of codex's tokens in their latest
# completed periods came from dispatcher worktrees), so a pool that others exhausted said nothing about the pacer.
PACER_HEADROOM_TOLERANCE = 0.02
TOKEN_SHARE_CACHE_VERSION = 1


def _dispatch_root() -> str:
    import provision  # the one definition of where dispatched agents run

    return str(Path(provision.WORKTREES_DIR).expanduser())


def _encoded(path: str) -> str:
    """Claude Code's project-directory name for a working directory."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _file_token_hours(path: Path, pool: str, root: str) -> tuple[bool, dict[int, float]]:
    """(dispatched, {hour: tokens}) for one transcript: Claude assistant messages or Codex token_count deltas."""
    hours: dict[int, float] = collections.defaultdict(float)
    dispatched = False
    seen: set = set()
    previous = None
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if pool == "codex" and '"session_meta"' in line and previous is None and not dispatched:
                try:
                    cwd = str((json.loads(line).get("payload") or {}).get("cwd") or "")
                    dispatched = cwd == root or cwd.startswith(root + "/")
                except (ValueError, AttributeError):
                    pass
                continue
            marker = '"usage"' if pool == "claude" else '"token_count"'
            if marker not in line:
                continue
            try:
                row = json.loads(line)
                ts = pacing.timestamp(row.get("timestamp"))
                if ts is None:
                    continue
                if pool == "claude":
                    message = row.get("message") or {}
                    usage = message.get("usage") or {}
                    key = (message.get("id"), row.get("requestId"))
                    if row.get("type") != "assistant" or not key[0] or key in seen:
                        continue
                    seen.add(key)
                    value = sum(
                        float(usage.get(k) or 0)
                        for k in (
                            "input_tokens",
                            "output_tokens",
                            "cache_creation_input_tokens",
                            "cache_read_input_tokens",
                        )
                    )
                else:
                    info = (row.get("payload") or {}).get("info") or {}
                    cumulative = (info.get("total_token_usage") or {}).get("total_tokens")
                    if not isinstance(cumulative, (int, float)):
                        continue
                    # cumulative per session; a drop means a new counter, whose value is all new
                    value = (
                        cumulative - previous
                        if previous is not None and cumulative >= previous
                        else cumulative
                    )
                    previous = cumulative
                if value > 0 and math.isfinite(value):
                    hours[int(ts // 3600)] += value
            except (ValueError, TypeError, AttributeError):
                continue
    return dispatched, dict(hours)


def token_share(
    pool: str, start: float, end: float, *, root_dir: Path | None = None
) -> dict | None:
    """{total, dispatched, share} of POOL's tokens in [start, end), by the hour; None when no tokens were read.

    Dispatched = a session whose working directory is a dispatcher worktree (provision.WORKTREES_DIR): Claude Code
    names a project directory after it, and a Codex rollout's session_meta records it. Per-file results are cached
    by file identity, so a later read parses only the files that changed.
    """
    root_dir = (
        (CLAUDE_PROJECTS if pool == "claude" else CODEX_SESSIONS) if root_dir is None else root_dir
    )
    worktrees = _dispatch_root()
    key = hashlib.sha256(f"{pool}:{Path(root_dir).resolve()}:{worktrees}".encode()).hexdigest()
    cache_path = Path(tempfile.gettempdir()) / f"orch-token-share-{os.getuid()}-{key}.json"
    cache = read_json(cache_path)
    files = (
        cache.get("files", {})
        if isinstance(cache, dict) and cache.get("version") == TOKEN_SHARE_CACHE_VERSION
        else {}
    )
    total = dispatched_total = 0.0
    changed = False
    for path in sorted(Path(root_dir).glob("**/*.jsonl")):
        try:
            stat = path.stat()
            if stat.st_mtime < start:
                continue
            identity = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]
            entry = files.get(str(path))
            if not isinstance(entry, dict) or entry.get("identity") != identity:
                flag, hours = _file_token_hours(path, pool, worktrees)
                if pool == "claude":
                    top = path.relative_to(root_dir).parts[0]
                    flag = top == _encoded(worktrees) or top.startswith(_encoded(worktrees) + "-")
                entry = {"identity": identity, "dispatched": flag, "hours": hours}
                files[str(path)] = entry
                changed = True
        except (OSError, ValueError):
            continue
        for hour, tokens in entry["hours"].items():
            if start <= int(hour) * 3600 < end:
                total += tokens
                dispatched_total += tokens if entry["dispatched"] else 0
    if changed:
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=cache_path.parent, delete=False) as out:
                json.dump({"version": TOKEN_SHARE_CACHE_VERSION, "files": files}, out)
            Path(out.name).replace(cache_path)
        except OSError:
            pass
    if total <= 0:
        return None
    return {"total": total, "dispatched": dispatched_total, "share": dispatched_total / total}


def pacer_verdict(final: dict, share: dict | None) -> dict | None:
    """Pass 1 for the pacer's own usage: the pool reached its band floor and the pacer stayed in the headroom
    the rest left. None when the share is unmeasured."""
    if share is None:
        return None
    u = final["u"]
    pacer = share["share"] * u
    others = u - pacer
    headroom = max(0.0, final["hi"] - others)
    passed = u >= final["lo"] and pacer <= headroom + PACER_HEADROOM_TOLERANCE
    return {"pacer": pacer, "others": others, "headroom": headroom, "passed": passed}


def pass_numbers(handoff: Path, now: float) -> dict:
    """The three #668 pass numbers as data for the feature goals ledger; read-only.

    Each field is {value, evidence_class, as_of, reason}. A value of None is unmeasured and
    carries the report's own reason; it is never coerced to zero.
    """
    snapshots = pacing_snapshots(handoff, now)
    as_of = int(now)
    finals = {pool: final_usage(snapshots, pool, now) for pool in ("codex", "claude")}
    measured = {}
    detail_parts = []
    for pool, f in finals.items():
        if f is not None:
            total = f"total u(T1)={f['u']:.3f} in [{f['lo']:.3f},{f['hi']:.3f}]={f['passed']}"
            verdict = pacer_verdict(f, token_share(pool, f["period_start"], f["period_end"]))
            if verdict is None:
                detail_parts.append(
                    f"{pool} pacer share unmeasured (no token transcripts); FYI {total}"
                )
                continue
            measured[pool] = verdict
            detail_parts.append(
                f"{pool} pacer u={verdict['pacer']:.3f} vs headroom {verdict['headroom']:.3f} left by "
                f"others' {verdict['others']:.3f}={verdict['passed']}; FYI {total}"
            )
            continue
        t1 = latest_completed_period_end(snapshots, pool, now)
        if t1 is not None:
            detail_parts.append(
                f"{pool} unmeasured at T1={t1} (no valid pre-T1 observation for latest completed period)"
            )
        else:
            detail_parts.append(f"{pool} unmeasured (no source-confirmed completed period)")
    detail = "; ".join(detail_parts)
    # Share of BOTH pools in band: an unmeasured pool has not shown it is in band, so one pool in
    # band and one unmeasured reads 0.5, never 1.0. None only when neither pool is measured.
    usage = {
        "value": (sum(f["passed"] for f in measured.values()) / len(finals) if measured else None),
        "evidence_class": PASS_EVIDENCE,
        "as_of": as_of,
        "reason": detail,
    }
    period = period_results(handoff, snapshots, now)
    line2, line3 = (period["lines"] + ["", ""])[:2]
    share = period["share"]
    return {
        "usage_in_target_band": usage,
        "quota_incidents_while_other_ok": {
            "value": period["incidents"],
            "evidence_class": PASS_EVIDENCE,
            "as_of": as_of,
            "reason": line2[:400],
        },
        PASS3_SHARE_REPORT_KEY: {
            "value": None if share is None else float(share["passed"]),
            "evidence_class": PASS_EVIDENCE,
            "as_of": as_of,
            # pass 3 names two pools x three states; 400 characters cut the second pool off
            "reason": line3[:800],
        },
    }
