#!/usr/bin/env python3
"""campaign_trial.py - the paired live trial of the codemod-campaign capability (owner, 2026-12-09).

OWNER DECISION (2026-12-09, "Paired trial"): "Build a campaign detector; on the next fleet campaign,
turn the range lane on for a random half of the repos only, with the usual route on the other half.
Compare hours to close, rounds and repairs. Undo: flag off."

A FLEET CAMPAIGN is one mechanical change filed as one issue per repo in at least `MIN_REPOS` fleet
repos within `WINDOW_S` of the first. Two arrived in the 54 days to 2026-12-09 ("Raise the Python
floor from 3.12 to 3.13", 17 repos; "CI still tests Python 3.12", 16 repos), both session-filed and
both delivered issue by issue through the opener, never through the codemod lane.

The rails, all deterministic (no model call):

  detect   groups issues by `normalise_title` within the window, one issue per repo, fleet repos only,
           and drops the series `excluded_series` names (autopilot coverage rounds, perf(ci) tasks,
           bot-filed series): those repeat a TITLE across repos but are not one mechanical change.
  assign   a seeded shuffle splits the campaign's repos into `range` and `usual` (range gets
           floor(n/2)); a repo that joins later goes to the smaller arm, a seeded coin on a tie. Each
           member is recorded ONCE in the Brain (`campaign_trial_members`, INSERT OR IGNORE).
  screen   runs inside opener-core's round, after it reads its demand and BEFORE it handles any
           candidate. It detects over the opener's own candidates, records new members, and renews a
           pid-less claim (`TRIAL_AGENT`) on every live range member, so the opener's own
           `blocked_reason` sees "live claim by campaign-trial" and skips it.
  dispatch the same screen call then runs the range lane for the range members synchronously
           (`dispatch_range`), still before the opener's loop: release the lease, plan through
           `range_lane_rollout.build_rollout` (router claim per target), launch with
           `dispatcher.run` one target at a time, committing each launch to the Brain as it
           happens (`record_launch`). Same process, same order: the opener cannot reach those
           targets first. A target's attempt reads `dispatched`, `dispatch_failed` (the child says
           it did not launch), `dispatch_blocked`, or `dispatch_unknown` (the child's report was
           lost and no launch record or live claim shows a launch): unknown is not failed.
  read     per member: hours filed -> closed, agent rounds (Brain runs on the issue and its PRs),
           repair/follow-up issues that cite it, and closed-unmerged PRs; the comparison range vs
           usual. Its completion condition: every member closed, or `READ_AFTER_S` since filing.

THE RACE AND HOW IT IS CLOSED. The opener starts issues a median ~14 min after filing; the hourly
tick or the daily range slot would arrive after it. So the detector lives in the opener's round
itself, between `read_demand()` and the first `handle()`. A campaign issue the opener started in an
earlier round, before the campaign reached `MIN_REPOS` (a filing burst straddling a round), is not
in the opener's candidates, so it is in neither arm: `pre_started`, counted, never randomised.

LATCHED-GATE CHECK (written before merge, ~/.claude/CLAUDE.md):
  claim     1. Decremented by: claims' own TTL (`claims.CLAIM_TTL_DEFAULT`, 30 min) on a pid-less meta;
               `holder()` stops reporting it, `reap_stale()` removes it. Renewal happens only in a
               screen with the trial on and the member live. 2. Runs while closed: yes, expiry is
               evaluated by every reader, no process needs to run. 3. One window: the lease is renewed
               each opener round (~15 min) and expires on the SAME constant the opener reads through
               `claims.holder`. 4. Prints `leases L, stall-due S, released R` every screen; drained
               reads `leases 0`.
  stall     1. Decremented by: `STALL_S` (48 h) after assignment with the member still in the opener's
               candidates (no PR) -> release + `range_stalled`. 2. Runs while closed: the screen runs
               every opener round whatever the lease state. 3. One population: the opener's
               candidates both detect and drain. 4. `stall-due` and `released` print beside `leases`.
  kill      `ORCH_CAMPAIGN_TRIAL=0` or the file `$ORCH_STATE_DIR/campaign-trial/off`: the next screen
               releases every lease and records `trial_disabled`; if no screen runs, the leases lapse
               on their TTL within 30 min. Fails toward motion: the opener takes every issue.

The trial's dispatch does not read the global `ORCH_RANGE_LANE_ROLLOUT`: the owner's decision
authorises the range lane for THIS trial's range half only, and the kill switch above is its undo.
"""

from __future__ import annotations

import argparse
import calendar
import hashlib
import json
import os
import random
import re
import sqlite3
import statistics
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import capabilities
from claims import CAMPAIGN_TRIAL_AGENT as TRIAL_AGENT

CAPABILITY_ID = "codemod-campaign"
RANGE_CAPABILITY_ID = "range-lane-rollout"
OWNER_DECISION_DATE = "2026-12-09"
ENV_FLAG = "ORCH_CAMPAIGN_TRIAL"
WINDOW_S = 72 * 3600
MIN_REPOS = 3
STALL_S = 48 * 3600
READ_AFTER_S = 30 * 86400
STOP_RULE = "2027-03-31"
# "On the NEXT fleet campaign": an issue filed before the decision, or more than one window ago, is
# never enrolled, so an old open group cannot become a trial the day this ships.
TRIAL_START_TS = 1796774400  # 2026-12-09T00:00:00Z
MAX_DISPATCH_ATTEMPTS = 2
DISPATCH_TIMEOUT_S = 300
ARMS = ("range", "usual")
# A member's lease stops being renewed once one of these is recorded for it.
TERMINAL_EVENTS = frozenset({"range_stalled", "released", "trial_disabled"})
# Every dispatch attempt outcome counts toward MAX_DISPATCH_ATTEMPTS so failing or blocked
# dispatches do not retry synchronously every opener round for 48 h. `dispatch_unknown` is an
# attempt whose launch could not be determined (the dispatch child died before reporting it and no
# launch record or live agent claim says it started): it counts as an attempt, never as a failure.
DISPATCH_ATTEMPT_EVENTS = frozenset(
    {"dispatched", "dispatch_failed", "dispatch_blocked", "dispatch_unknown"}
)

# Brain tables (feedback.SCHEMA carries the same DDL; this module creates them too so a read-only
# caller with an old Brain still gets a schema). Members are written once; events and screen runs
# are append-only.
MEMBERS_DDL = (
    "CREATE TABLE IF NOT EXISTS campaign_trial_members ("
    "campaign_id TEXT NOT NULL, target TEXT NOT NULL, arm TEXT NOT NULL, title_key TEXT NOT NULL, "
    "title TEXT NOT NULL, first_ts INTEGER NOT NULL, filed_ts INTEGER NOT NULL, seed TEXT NOT NULL, "
    "assigned_ts INTEGER NOT NULL, PRIMARY KEY (campaign_id, target))"
)
EVENTS_DDL = (
    "CREATE TABLE IF NOT EXISTS campaign_trial_events ("
    "campaign_id TEXT NOT NULL, target TEXT NOT NULL, event TEXT NOT NULL, ts INTEGER NOT NULL, "
    "detail TEXT)"
)
SCREENS_DDL = (
    "CREATE TABLE IF NOT EXISTS campaign_trial_screens ("
    "ts INTEGER NOT NULL, enabled INTEGER NOT NULL, candidates INTEGER NOT NULL, "
    "detected INTEGER NOT NULL)"
)

# Series that repeat one TITLE across repos but are not one mechanical change. DATA: (name, title
# pattern, reason). Measured on the 90-day fleet history (2026-12-09): the autopilot coverage rounds
# and the perf(ci) task series were the only >=3-repo title groups besides the two campaigns.
EXCLUDED_SERIES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "autopilot-coverage-round",
        re.compile(r"\bauto-?pilot round \d+\b", re.I),
        "per-repo coverage work: each repo's uncovered lines differ, not one change",
    ),
    (
        "perf-ci-task",
        re.compile(r"^\s*perf\(ci\)", re.I),
        "per-repo CI timing work measured against each repo's own suite",
    ),
)
# Labels that mark the same series when the title does not.
EXCLUDED_LABELS = frozenset({"agents:auto-pilot", "coverage-autopilot", "autopilot:coverage"})


def _state_dir() -> Path:
    return Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator"))


def off_file() -> Path:
    return _state_dir() / "campaign-trial" / "off"


def retired() -> bool:
    """The row is retired by decision, which ends the trial (owner decision 2026-12-25). An unreadable
    ledger is not a retirement; an expiry is not a decision."""
    import renewal_conditions

    try:
        row = capabilities.load_declared(capabilities.REG).get(CAPABILITY_ID)
    except Exception as exc:  # noqa: BLE001 - fail toward motion, and say so
        print(
            f"campaign trial: ledger {capabilities.REG} unread, so not taken as retired: {exc!r}",
            file=sys.stderr,
        )
        return False
    return renewal_conditions._retired_by_decision(row)


def enabled() -> bool:
    """On unless the env flag is 0, the off file exists or the row is retired by decision."""
    return os.environ.get(ENV_FLAG, "1") != "0" and not off_file().exists() and not retired()


def fleet() -> list[str]:
    import backlog

    return list(backlog.SUPPORTED_REPOS)


# ---------------------------------------------------------------- detector


_PRIORITY = re.compile(r"^\s*(?:\[[^\]]{1,24}\]\s*)+")
_SPACE = re.compile(r"\s+")


def normalise_title(title: str) -> str:
    """Lowercase, leading bracket tags (`[P2]`, `[backlog]`) dropped, whitespace collapsed, and
    trailing punctuation trimmed. Nothing repo-specific is removed: a campaign repeats ONE title."""
    text = _PRIORITY.sub("", str(title or ""))
    return _SPACE.sub(" ", text).strip().strip(".:;").lower()


def _labels(issue: dict) -> list[str]:
    raw = issue.get("labels")
    if isinstance(raw, dict):
        raw = raw.get("nodes")
    out = []
    for label in raw or []:
        out.append(str(label.get("name") if isinstance(label, dict) else label))
    return out


def _author(issue: dict) -> str:
    author = issue.get("author")
    if isinstance(author, dict):
        return str(author.get("login") or "")
    return str(author or "")


def excluded_series(issue: dict) -> str | None:
    """The name of the non-campaign series this issue belongs to, or None."""
    title = str(issue.get("title") or "")
    for name, pattern, _reason in EXCLUDED_SERIES:
        if pattern.search(title):
            return name
    if EXCLUDED_LABELS & set(_labels(issue)):
        return "autopilot-coverage-round"
    author_obj = issue.get("author")
    author = _author(issue)
    is_bot = author.endswith(("[bot]", "-bot")) or author.startswith("app/")
    if is_bot or (
        isinstance(author_obj, dict)
        and (author_obj.get("is_bot") or author_obj.get("__typename") == "Bot")
    ):
        return "bot-filed"
    return None


def _repo(issue: dict) -> str:
    repo = issue.get("repository")
    if isinstance(repo, dict):
        return str(repo.get("nameWithOwner") or "")
    return str(repo or "")


def _ts(value: Any) -> int:
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value or "")
    if not text:
        return 0
    try:
        stamp = calendar.timegm(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, OverflowError):
        return 0
    return stamp if stamp > 0 else 0  # GitHub's 0001-01-01 "not closed" reads as absent


def split_at_trial_start(issues: Iterable[dict]) -> tuple[list[dict], list[dict]]:
    """(issues filed at or after TRIAL_START_TS, issues filed before it).

    ONE boundary for both sides of the chain: `screen` enrols only the first half, and the value-chain
    monitor counts demand the screen could have offered from the same half. Counting a 90-day window
    against a surface live since TRIAL_START_TS read every pre-trial campaign as `not_offered`, a
    wiring break that no wiring could clear (2026-12-10: demand 5, all filed 2026-09-24..10-29)."""
    since: list[dict] = []
    before: list[dict] = []
    for issue in issues:
        stamp = _ts(issue.get("createdAt") or issue.get("created_ts"))
        (since if stamp >= TRIAL_START_TS else before).append(issue)
    return since, before


def campaign_id(title_key: str, first_ts: int) -> str:
    day = time.strftime("%Y%m%d", time.gmtime(first_ts))
    return "ct-" + day + "-" + hashlib.sha256(title_key.encode()).hexdigest()[:8]


def detect(
    issues: Iterable[dict],
    *,
    fleet_repos: Iterable[str] | None = None,
    window_s: int = WINDOW_S,
    min_repos: int = MIN_REPOS,
) -> dict[str, Any]:
    """Group issues into campaigns. Returns {"campaigns": [...], "excluded": {series: groups}}.

    One campaign = one normalised title, members filed within `window_s` of the cluster's first
    member, at most one issue per repo (the earliest), at least `min_repos` distinct fleet repos."""
    allowed = {r.lower() for r in (fleet_repos if fleet_repos is not None else fleet())}
    by_key: dict[str, list[dict]] = {}
    outside: dict[str, list[tuple[int, str]]] = {}
    excluded_rows: dict[str, set[str]] = {}
    for issue in issues:
        repo = _repo(issue)
        key = normalise_title(str(issue.get("title") or ""))
        if not key:
            continue
        if repo.lower() not in allowed:
            # Counted beside the campaign, never in it: a repo outside the fleet has no lane.
            outside.setdefault(key, []).append((_ts(issue.get("createdAt")), repo))
            continue
        series = excluded_series(issue)
        if series:
            excluded_rows.setdefault(series, set()).add(key)
            continue
        by_key.setdefault(key, []).append(
            {
                "target": f"{repo}#{issue.get('number')}",
                "repo": repo,
                "number": int(issue.get("number") or 0),
                "title": str(issue.get("title") or ""),
                "filed_ts": _ts(issue.get("createdAt") or issue.get("created_ts")),
                "closed_ts": _ts(issue.get("closedAt")) or None,
            }
        )
    campaigns = []
    for key, rows in sorted(by_key.items()):
        rows.sort(key=lambda r: (r["filed_ts"], r["target"]))
        clusters: list[list[dict]] = []
        for row in rows:
            if clusters and row["filed_ts"] - clusters[-1][0]["filed_ts"] <= window_s:
                clusters[-1].append(row)
            else:
                clusters.append([row])
        for cluster in clusters:
            members: dict[str, dict] = {}
            for row in cluster:
                members.setdefault(row["repo"].lower(), row)
            if len(members) < min_repos:
                continue
            first = cluster[0]["filed_ts"]
            beyond = sorted({r for t, r in outside.get(key, []) if 0 <= t - first <= window_s})
            campaigns.append(
                {
                    "campaign_id": campaign_id(key, first),
                    "title_key": key,
                    "title": cluster[0]["title"],
                    "first_ts": first,
                    "repos": len(members),
                    "outside_fleet": beyond,
                    "members": sorted(members.values(), key=lambda r: r["target"]),
                }
            )
    campaigns.sort(key=lambda c: (c["first_ts"], c["campaign_id"]))
    return {
        "campaigns": campaigns,
        "excluded": {name: sorted(keys) for name, keys in sorted(excluded_rows.items())},
    }


def excluded_groups(issues: Iterable[dict], **kw: Any) -> dict[str, int]:
    """How many >=MIN_REPOS title groups each exclusion rule removed (the rule's measured reach)."""
    rows = list(issues)
    kept = {c["title_key"] for c in detect(rows, **kw)["campaigns"]}
    unfiltered = [dict(r, author={"login": "x"}) for r in rows]
    out: dict[str, int] = {}
    saved = EXCLUDED_SERIES, EXCLUDED_LABELS
    try:
        globals()["EXCLUDED_SERIES"], globals()["EXCLUDED_LABELS"] = (), frozenset()
        everything = detect(unfiltered, **kw)["campaigns"]
    finally:
        globals()["EXCLUDED_SERIES"], globals()["EXCLUDED_LABELS"] = saved
    for camp in everything:
        if camp["title_key"] in kept:
            continue
        probe = {"title": camp["title"], "labels": [], "author": {"login": "x"}}
        name = excluded_series(probe) or "bot-filed-or-label"
        out[name] = out.get(name, 0) + 1
    return out


# ---------------------------------------------------------------- assignment and store


def seed_for(cid: str) -> str:
    return hashlib.sha256(("campaign-trial:" + cid).encode()).hexdigest()[:16]


def split(cid: str, targets: list[str]) -> dict[str, str]:
    """Seeded 50/50 split: range gets floor(n/2), usual the rest. Same input -> same split."""
    order = sorted(targets)
    random.Random(int(seed_for(cid), 16)).shuffle(order)
    n_range = len(order) // 2
    return {t: ("range" if i < n_range else "usual") for i, t in enumerate(order)}


def late_arm(cid: str, target: str, counts: dict[str, int]) -> str:
    """A repo that joins a recorded campaign goes to the smaller arm; a seeded coin on a tie."""
    if counts.get("range", 0) != counts.get("usual", 0):
        return "range" if counts.get("range", 0) < counts.get("usual", 0) else "usual"
    coin = int(hashlib.sha256(f"{seed_for(cid)}:{target}".encode()).hexdigest(), 16) & 1
    return ARMS[coin]


def connect(db_path: Path | None = None) -> sqlite3.Connection:
    if db_path is None:
        import feedback

        conn = feedback._conn()
    else:
        conn = sqlite3.connect(str(db_path), timeout=5)
    conn.execute(MEMBERS_DDL)
    conn.execute(EVENTS_DDL)
    conn.execute(SCREENS_DDL)
    conn.commit()
    return conn


def members(conn: sqlite3.Connection, cid: str | None = None) -> list[dict]:
    sql = (
        "SELECT campaign_id,target,arm,title_key,title,first_ts,filed_ts,seed,assigned_ts "
        "FROM campaign_trial_members"
    )
    args: tuple = ()
    if cid:
        sql += " WHERE campaign_id=?"
        args = (cid,)
    cols = (
        "campaign_id",
        "target",
        "arm",
        "title_key",
        "title",
        "first_ts",
        "filed_ts",
        "seed",
        "assigned_ts",
    )
    return [dict(zip(cols, row)) for row in conn.execute(sql + " ORDER BY target", args)]


def events(conn: sqlite3.Connection, cid: str | None = None) -> list[dict]:
    sql = "SELECT campaign_id,target,event,ts,detail FROM campaign_trial_events"
    args: tuple = ()
    if cid:
        sql += " WHERE campaign_id=?"
        args = (cid,)
    cols = ("campaign_id", "target", "event", "ts", "detail")
    return [dict(zip(cols, row)) for row in conn.execute(sql + " ORDER BY ts, rowid", args)]


def record_event(
    conn: sqlite3.Connection, cid: str, target: str, event: str, now: int, detail: Any = None
) -> None:
    conn.execute(
        "INSERT INTO campaign_trial_events (campaign_id,target,event,ts,detail) VALUES (?,?,?,?,?)",
        (cid, target, event, int(now), None if detail is None else json.dumps(detail)),
    )


def _detail(event: dict) -> Any:
    raw = event.get("detail")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError, RecursionError):  # free text, or JSON nested past the stack
        return raw


def _exact_ts(value: Any) -> int | None:
    """A correction's ts as a non-negative int, or None; never raises. Only ASCII digits convert:
    `str.isdigit` is also True for "²" and other Unicode digits that `int()` rejects, and a digit
    string past `sys.get_int_max_str_digits()` (4300 by default) makes `int()` raise too."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            try:
                return int(text)
            except ValueError:
                return None
    return None


def effective_events(ev: list[dict]) -> list[dict]:
    """The events with every corrected row removed; the table itself is never rewritten.

    Events are append-only. A row whose detail carries `{"corrects": {"event": E, "ts": T}}`
    supersedes the row (same campaign, same target, event E, ts T) it names, so every reader sees
    the corrected record while the table keeps both rows and the reason for the correction.

    A correction that does not name an event and an exact integer ts is ignored and reported on
    stderr; the row it meant to correct stays effective. It never raises: every screen (the kill
    switch's lease release included) and every read passes through here."""
    corrected: set[tuple[str, str, str, int]] = set()
    invalid: list[str] = []
    for e in ev:
        detail = _detail(e)
        fix = detail.get("corrects") if isinstance(detail, dict) else None
        if not isinstance(fix, dict):
            continue
        ts = _exact_ts(fix.get("ts"))
        if not fix.get("event") or ts is None:
            invalid.append(f"{e['campaign_id']} {e['target']} {e['event']}@{e['ts']}")
            continue
        corrected.add((e["campaign_id"], e["target"], str(fix["event"]), ts))
    if invalid:
        print(
            f"campaign-trial: ignored {len(invalid)} invalid correction(s) (need event and integer "
            f"ts): {'; '.join(invalid[:5])}",
            file=sys.stderr,
        )
    if not corrected:
        return list(ev)
    return [e for e in ev if (e["campaign_id"], e["target"], e["event"], e["ts"]) not in corrected]


def dispatched_counts(conn: sqlite3.Connection, cid: str) -> dict[str, int]:
    """`dispatched` rows per target of one campaign (read before and after a dispatch, so screen
    can see which launches the dispatch child recorded itself)."""
    return {
        str(target): int(n)
        for target, n in conn.execute(
            "SELECT target, COUNT(*) FROM campaign_trial_events "
            "WHERE campaign_id=? AND event='dispatched' GROUP BY target",
            (cid,),
        )
    }


def record_launch(conn: sqlite3.Connection, cid: str, launched: dict) -> bool:
    """The per-target record written AT launch, by the process that launched the agent.

    The range lane runs in a child process; its report to `screen` is one JSON line printed at the
    end. If the child dies after launching some targets, that report is lost with it, and on
    2026-12-12 the trial recorded its only range-arm launch (Counter_Risk#1313) as
    `dispatch_failed`. A row committed here survives the child. Never raises: an unwritable
    record leaves the launch in the child's report, which `screen` records instead."""
    try:
        record_event(
            conn,
            cid,
            str(launched["target"]),
            "dispatched",
            int(time.time()),
            {
                "cid": cid,
                "agent": launched.get("agent"),
                "run_id": launched.get("run_id"),
                "recorded_by": "dispatch",
            },
        )
        conn.commit()
        return True
    except Exception:  # noqa: BLE001 - a record failure must not turn a launch into a failure
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return False


def record_screen(
    conn: sqlite3.Connection, now: int, *, is_enabled: bool, candidates: int, detected: int
) -> None:
    conn.execute(
        "INSERT INTO campaign_trial_screens (ts,enabled,candidates,detected) VALUES (?,?,?,?)",
        (int(now), 1 if is_enabled else 0, int(candidates), int(detected)),
    )


def record_campaign(conn: sqlite3.Connection, camp: dict, now: int) -> list[dict]:
    """Record the campaign's not-yet-recorded members once (INSERT OR IGNORE); returns new rows."""
    cid = camp["campaign_id"]
    existing = {m["target"]: m for m in members(conn, cid)}
    new = [m for m in camp["members"] if m["target"] not in existing]
    if not new:
        return []
    if not existing:
        arms = split(cid, [m["target"] for m in new])
    else:
        counts = {arm: sum(1 for m in existing.values() if m["arm"] == arm) for arm in ARMS}
        arms = {}
        for m in sorted(new, key=lambda r: r["target"]):
            arms[m["target"]] = late_arm(cid, m["target"], counts)
            counts[arms[m["target"]]] += 1
    rows = []
    for m in new:
        row = {
            "campaign_id": cid,
            "target": m["target"],
            "arm": arms[m["target"]],
            "title_key": camp["title_key"],
            "title": camp["title"],
            "first_ts": int(camp["first_ts"]),
            "filed_ts": int(m["filed_ts"]),
            "seed": seed_for(cid),
            "assigned_ts": int(now),
        }
        conn.execute(
            "INSERT OR IGNORE INTO campaign_trial_members "
            "(campaign_id,target,arm,title_key,title,first_ts,filed_ts,seed,assigned_ts) "
            "VALUES (:campaign_id,:target,:arm,:title_key,:title,:first_ts,:filed_ts,:seed,"
            ":assigned_ts)",
            row,
        )
        rows.append(row)
    return rows


# ---------------------------------------------------------------- screen (inside opener-core)


def _default_claim(target: str) -> bool:
    import claims

    return claims.claim(target, TRIAL_AGENT, pid=0)


def _default_release(target: str) -> bool:
    import claims

    return claims.release(target, TRIAL_AGENT)


def _default_holder(target: str) -> str | None:
    import claims

    h = claims.holder(target)
    return None if not h else str(h.get("agent") or "unknown")


def _child_report(stdout: str) -> dict | None:
    """The dispatch child's report: its stdout, or its last line when something printed first."""
    text = (stdout or "").strip()
    if not text:
        return None  # an exit 0 with nothing printed is a report that did not arrive
    for candidate in (text, text.splitlines()[-1]):
        try:
            got = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(got, dict):
            return got
    return None


def _default_dispatch(cid: str, targets: list[str]) -> dict:
    """Run the range lane for these targets in a child process and wait for it (the opener's loop
    must not start before the range lane holds its own claims).

    `lost: True` means the child's own per-target report did not arrive (it exited non-zero, timed
    out, or printed no report): what it launched is then read from the launch records it commits as
    it goes (`record_launch`) and from the live claims, never assumed to be nothing."""
    argv = [sys.executable, str(Path(__file__).resolve()), "dispatch", "--campaign", cid]
    for target in targets:
        argv += ["--target", target]
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=DISPATCH_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}", "lost": True}
    report = _child_report(done.stdout) if done.returncode == 0 else None
    if report is None:
        tail = (done.stderr or done.stdout or "")[-300:]
        return {"error": f"exit {done.returncode}: {tail}", "lost": True}
    return report


def _default_launch_evidence(target: str, since: int) -> dict | None:
    """Did the range lane start an agent on `target` at or after `since`? The live claim says so:
    `dispatcher._spawn` stamps run_id, pid and started_ts on the agent's claim after it starts the
    process, and the range dispatch's items are task_type `codemod`. None when no such claim is
    live (not started, or already finished: the caller records that as unknown, not failed)."""
    import claims

    meta = claims.holder(target) or {}
    agent = meta.get("agent")
    if not agent or agent == TRIAL_AGENT or not meta.get("run_id"):
        return None
    if meta.get("task_type") != "codemod" or int(meta.get("started_ts") or 0) < int(since):
        return None
    return {"agent": agent, "run_id": meta.get("run_id"), "started_ts": meta.get("started_ts")}


def _candidate_issue(cand: dict) -> dict:
    return {
        "repository": cand.get("repository"),
        "number": cand.get("number"),
        "title": cand.get("title") or "",
        "labels": cand.get("labels") or [],
        "createdAt": cand.get("createdAt") or "",
        "author": cand.get("author") or {},
    }


def classify_dispatch(
    cid: str,
    targets: list[str],
    result: dict,
    *,
    recorded_at_launch: set[str],
    launch_fn: Callable[[str], dict | None],
) -> dict[str, tuple[str, Any]]:
    """Each target's attempt outcome as (event, detail); detail None on `dispatched` means the
    dispatch child already committed that launch row itself.

    `dispatched`: the child recorded the launch as it happened, or its report names the target
    launched, or (its report lost, or naming an error for this target) the live agent claim shows
    the range lane started it. `dispatch_failed`: the child says this target did not launch (its own
    per-target error, or a batch error it reported before reaching any launch). `dispatch_unknown`:
    the child's report was lost and nothing shows a launch. Unknown is not failed: before
    2026-12-12 a lost report recorded every target `dispatch_failed`, launched ones included."""
    launched = {
        str(r.get("target")): r for r in result.get("launched") or [] if isinstance(r, dict)
    }
    failed = {
        str(r.get("target")): str(r.get("error") or "failed")
        for r in result.get("failed") or []
        if isinstance(r, dict)
    }
    skipped = {
        str(r.get("target")): r.get("reason")
        for r in result.get("skipped") or []
        if isinstance(r, dict)
    }
    error = str(result.get("error") or "")[:300]
    lost = bool(result.get("lost"))
    out: dict[str, tuple[str, Any]] = {}
    for target in targets:
        if target in recorded_at_launch:
            out[target] = ("dispatched", None)
            continue
        if target in launched:
            row = launched[target]
            detail = {"cid": cid}
            detail.update({k: row[k] for k in ("agent", "run_id") if row.get(k)})
            out[target] = ("dispatched", detail)
            continue
        if lost or target in failed:
            try:
                evidence = launch_fn(target)
            except Exception:  # noqa: BLE001 - an unreadable claim is no evidence either way
                evidence = None
            if evidence:
                why = failed.get(target) or error or "dispatch report lost"
                out[target] = (
                    "dispatched",
                    {"cid": cid, "reconciled": evidence, "report": why[:300]},
                )
                continue
        if lost:
            out[target] = ("dispatch_unknown", error or "dispatch report lost")
        elif target in failed:
            out[target] = ("dispatch_failed", failed[target][:300])
        elif error:
            out[target] = ("dispatch_failed", error)
        else:
            reason = skipped.get(target)
            blocked = reason if reason is not None else result.get("blocked")
            out[target] = ("dispatch_blocked", blocked if blocked is not None else "not_launched")
    return out


def screen(
    candidates: list[dict],
    *,
    now: float | None = None,
    conn: sqlite3.Connection | None = None,
    claim_fn: Callable[[str], bool] = _default_claim,
    release_fn: Callable[[str], bool] = _default_release,
    holder_fn: Callable[[str], str | None] = _default_holder,
    dispatch_fn: Callable[[str, list[str]], dict] = _default_dispatch,
    launch_fn: Callable[[str, int], dict | None] = _default_launch_evidence,
    fleet_repos: Iterable[str] | None = None,
    apply: bool = True,
) -> dict[str, Any]:
    """One opener round's trial pass. Returns what it did, with blocking and drainable counts."""
    now_i = int(time.time() if now is None else now)
    own = conn is None
    conn = conn or connect()
    out: dict[str, Any] = {
        "enabled": enabled(),
        "detected": [],
        "new_members": 0,
        "leases": 0,
        "stall_due": 0,
        "released": 0,
        "dispatched": [],
        "pre_started": 0,
        "lease_lost": 0,
    }
    try:
        cand_targets = {
            f"{c.get('repository')}#{c.get('number')}": c for c in candidates if c.get("number")
        }
        recorded = members(conn, None)
        ev = effective_events(events(conn, None))
        terminal = {(e["campaign_id"], e["target"]) for e in ev if e["event"] in TERMINAL_EVENTS}
        attempts: dict[tuple[str, str], int] = {}
        dispatched_ever: set[tuple[str, str]] = set()
        for e in ev:
            pair = (e["campaign_id"], e["target"])
            if e["event"] in DISPATCH_ATTEMPT_EVENTS:
                attempts[pair] = attempts.get(pair, 0) + 1
            if e["event"] == "dispatched":
                dispatched_ever.add(pair)
        live_range = [
            m
            for m in recorded
            if m["arm"] == "range" and (m["campaign_id"], m["target"]) not in terminal
        ]
        if not out["enabled"]:
            for m in live_range:
                if apply:
                    release_fn(m["target"])
                    record_event(conn, m["campaign_id"], m["target"], "trial_disabled", now_i)
                out["released"] += 1
            if apply:
                record_screen(
                    conn, now_i, is_enabled=False, candidates=len(cand_targets), detected=0
                )
            conn.commit()
            return out
        # Detect over the opener's own candidates. A candidate already in a trial is not
        # re-detected; one whose title joins a recorded campaign inside its window joins it.
        in_trial = {m["target"] for m in recorded}
        since_start, _ = split_at_trial_start(
            _candidate_issue(c) for t, c in cand_targets.items() if t not in in_trial
        )
        fresh = [i for i in since_start if _ts(i.get("createdAt")) >= now_i - WINDOW_S]
        found = detect(fresh, fleet_repos=fleet_repos)["campaigns"]
        by_key: dict[str, dict] = {}
        for m in recorded:
            by_key.setdefault(m["title_key"], m)
        joined = {c["title_key"] for c in found}
        for key, anchor in by_key.items():
            if key in joined:
                continue
            late = [
                i
                for i in fresh
                if normalise_title(i["title"]) == key
                and not excluded_series(i)
                and 0 <= _ts(i["createdAt"]) - anchor["first_ts"] <= WINDOW_S
            ]
            if late:
                found.append(
                    {
                        "campaign_id": anchor["campaign_id"],
                        "title_key": key,
                        "title": anchor["title"],
                        "first_ts": anchor["first_ts"],
                        "members": [
                            {
                                "target": f"{i['repository']}#{i['number']}",
                                "filed_ts": _ts(i["createdAt"]),
                            }
                            for i in late
                        ],
                    }
                )
        for camp in found:
            existing = by_key.get(camp["title_key"])
            if existing and 0 <= camp["first_ts"] - existing["first_ts"] <= WINDOW_S:
                camp = {**camp, "campaign_id": existing["campaign_id"]}
                camp["first_ts"] = existing["first_ts"]
            if apply:
                new_rows = record_campaign(conn, camp, now_i)
                out["new_members"] += len(new_rows)
                for row in new_rows:
                    if row["arm"] == "range":
                        live_range.append(row)
            out["detected"].append(camp["campaign_id"])
        out["detected"] = sorted(set(out["detected"]))
        # Leases, stalls and dispatch for every live range member.
        to_dispatch: dict[str, list[str]] = {}
        for m in live_range:
            target, cid = m["target"], m["campaign_id"]
            if target not in cand_targets:
                continue  # closed or PR-linked: the opener/closer own it now; nothing to hold
            if now_i - int(m["assigned_ts"]) >= STALL_S:
                out["stall_due"] += 1
                if apply:
                    release_fn(target)
                    record_event(conn, cid, target, "range_stalled", now_i)
                out["released"] += 1
                continue
            holder = holder_fn(target)
            if holder and holder != TRIAL_AGENT:
                continue  # the range lane's agent holds it (dispatched and running)
            if apply:
                if claim_fn(target):
                    out["leases"] += 1
                else:
                    # A claim dir the trial cannot take: the opener may start this target.
                    out["lease_lost"] += 1
            if attempts.get((cid, target), 0) < MAX_DISPATCH_ATTEMPTS:
                to_dispatch.setdefault(cid, []).append(target)
        if apply:
            record_screen(
                conn,
                now_i,
                is_enabled=True,
                candidates=len(cand_targets),
                detected=len(out["detected"]),
            )
        conn.commit()
        if apply:
            for cid, targets in sorted(to_dispatch.items()):
                before = dispatched_counts(conn, cid)
                result = dispatch_fn(cid, sorted(targets))
                outcome = classify_dispatch(
                    cid,
                    sorted(targets),
                    result,
                    recorded_at_launch={
                        t for t, n in dispatched_counts(conn, cid).items() if n > before.get(t, 0)
                    },
                    launch_fn=lambda t: launch_fn(t, now_i),
                )
                for target in sorted(targets):
                    pair = (cid, target)
                    event, detail = outcome[target]
                    if event == "dispatched":
                        if detail is not None:  # None: the child committed this launch itself
                            record_event(conn, cid, target, "dispatched", now_i, detail)
                        dispatched_ever.add(pair)
                        attempts[pair] = attempts.get(pair, 0) + 1
                        out["dispatched"].append(target)
                        continue
                    record_event(conn, cid, target, event, now_i, detail)
                    attempts[pair] = attempts.get(pair, 0) + 1
                    # Once all dispatch attempts fail/block with zero launches, release the lease
                    # immediately (fail toward motion) instead of stalling 48 h on a dead lease.
                    if attempts[pair] >= MAX_DISPATCH_ATTEMPTS and pair not in dispatched_ever:
                        release_fn(target)
                        record_event(conn, cid, target, "released", now_i, "dispatch_exhausted")
                        out["released"] += 1
                    elif not claim_fn(target):
                        # Retries remain (or a prior dispatch already ran): keep the trial lease. A
                        # claim the trial cannot take is counted, never silent.
                        out["lease_lost"] += 1
                conn.commit()
        out["leases"] = sum(1 for m in live_range if holder_fn(m["target"]) == TRIAL_AGENT)
        return out
    finally:
        if own:
            conn.close()


def format_screen(out: dict) -> str:
    return (
        f"campaign-trial: {'on' if out.get('enabled') else 'OFF'}; detected "
        f"{len(out.get('detected') or [])}, new members {out.get('new_members', 0)}; leases "
        f"{out.get('leases', 0)}, stall-due {out.get('stall_due', 0)}, released "
        f"{out.get('released', 0)}, dispatched {len(out.get('dispatched') or [])}, lease lost "
        f"{out.get('lease_lost', 0)}"
    )


# ---------------------------------------------------------------- campaign JSON and dispatch


_TASKS = re.compile(r"^##+\s*Tasks?\b.*?$(.*?)(?=^##\s|\Z)", re.I | re.M | re.S)


def tasks_section(body: str) -> str:
    match = _TASKS.search(body or "")
    return (match.group(1) if match else body or "").strip()


def slug(text: str) -> str:
    out = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return out[:60].strip("-") or "campaign"


def build_campaign(cid: str, title: str, bodies: dict[str, str]) -> dict[str, Any]:
    """The codemod_lane campaign document for the range half (validated by its own validator).

    `bodies` maps each dispatched target (`owner/repo#N`) to ITS issue body. The record describes
    each repository's own work: until 2026-12-12 it was built from the first member's body, so
    ct-20261212-2f6ab962 listed Counter_Risk's three files for six repositories. Agents never read
    it (each assignment carries its own issue), but every reader of the record was misled."""
    per_repo = [
        {
            "repo": target.rsplit("#", 1)[0],
            "issue": target,
            "tasks": tasks_section(bodies[target]) or f"(no task list: see {target})",
        }
        for target in sorted(bodies)
    ]
    prompt_tasks = "\n\n".join(f"### {m['issue']}\n{m['tasks']}" for m in per_repo)
    return {
        "campaign": {
            "id": slug(cid),
            "title": title,
            "goal": f"Deliver the fleet campaign '{title}' in the trial's range half, one PR per repo",
            "repos": sorted({m["repo"] for m in per_repo}),
            "constraints": [
                "Change only what the campaign issue names; no unrelated edits",
                "One ready PR per repository that closes that repository's campaign issue",
            ],
            "definition_of_done": [
                "Each repository's campaign issue is closed by its merged PR",
                "The repository's CI is green on the PR",
            ],
        },
        "scope": {"include_globs": ["**/*"], "exclude_globs": [".git/**"], "max_files": 200},
        "recipe": {
            "tool": "custom",
            "language": "mixed",
            "summary": title,
            "command_template": "rg -n --hidden -l {pattern} .",
            "risk_level": "medium",
        },
        "rollout": {
            "batch_size": 1,
            "branch_prefix": f"codemod/{slug(cid)}",
            "pr_strategy": "per_repo",
        },
        "acceptance": ["Every task in the repository's campaign issue is checked off"],
        "validation": ["the repository's own CI"],
        "manual_review": ["Non-mechanical follow-ups are filed as issues, not folded into the PR"],
        "members": per_repo,
        "delegate_prompt": "Apply this fleet campaign in one repository, as one codemod, then open "
        "one ready PR that closes the repository's issue. Each repository's tasks are its own, "
        "from its own issue:\n\n" + prompt_tasks,
    }


def campaign_path(cid: str) -> Path:
    return _state_dir() / "campaign-trial" / f"{cid}.json"


def _gh_json(args: list[str]) -> Any:
    done = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60, check=True)
    return json.loads(done.stdout or "null")


def dispatch_range(
    cid: str,
    targets: list[str],
    *,
    conn: sqlite3.Connection | None = None,
    gh: Callable[[list[str]], Any] = _gh_json,
    plan_fn: Callable[..., dict] | None = None,
    run_fn: Callable[[dict], dict] | None = None,
    release_fn: Callable[[str], bool] = _default_release,
    release_unlaunched_fn: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Build and validate the campaign, then run the range lane for exactly these range members.

    Every target that does not launch gives back the claim the router took for it in this process,
    whether its plan raised, its rollout was ineligible, the guard or dispatcher skipped it, or its
    process creation failed (`claims.release_unlaunched`). A started worker retains its claim
    even if PID stamping fails. Until 2026-12-13 unlaunched claims stayed behind after the
    dispatch child exited: the trial could not re-lease the
    target, and the opener, reading the dead pid as free, started it the same round (Deliverable-
    Render#208 at 21:48:15 and Fine-Art-Archive#946 at 21:49:48 on 2026-12-12, after the router
    raised at 21:46:37)."""
    import codemod_lane

    own = conn is None
    conn = conn or connect()
    try:
        rows = {m["target"]: m for m in members(conn, cid)}
        bad = [t for t in targets if (rows.get(t) or {}).get("arm") != "range"]
        if bad:
            raise ValueError(f"not range members of {cid}: {bad}")
        if not enabled():
            return {"launched": [], "blocked": "trial disabled"}
        items, bodies = [], {}
        for target in targets:
            repo, number = target.rsplit("#", 1)
            issue = gh(
                ["issue", "view", number, "--repo", repo, "--json", "state,title,body,labels"]
            )
            if str(issue.get("state")) != "OPEN":
                continue
            bodies[target] = str(issue.get("body") or "")
            items.append(
                {
                    "target": target,
                    "task_type": "codemod",
                    "lane": "opener",
                    "title": issue.get("title"),
                    "labels": [lab.get("name") for lab in issue.get("labels") or []],
                    "prompt": "This issue is one repository's share of a fleet campaign (paired "
                    f"trial {cid}, range arm). Apply it as a codemod in this repository and open "
                    "one ready PR that closes the issue.\n\n" + bodies[target],
                }
            )
        if not items:
            return {"launched": [], "blocked": "no open range targets"}
        anchor = rows[targets[0]]
        campaign = build_campaign(cid, anchor["title"], bodies)
        errors = codemod_lane.validate_campaign(campaign)
        if errors:
            raise ValueError("campaign invalid: " + "; ".join(errors))
        path = campaign_path(cid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(campaign, indent=2) + "\n")
        # Release the trial's lease right before the router claims each target for its agent.
        for item in items:
            release_fn(item["target"])
        if release_unlaunched_fn is None:
            import claims

            release_unlaunched_fn = claims.release_unlaunched
        launched: list[dict] = []
        released_claims: list[str] = []  # filled in below, on every exit, the return included
        try:
            if plan_fn is None:
                import range_lane_rollout

                plan_fn = range_lane_rollout.build_rollout
            rollout = plan_fn(
                backlog_payload={"source": f"campaign-trial:{cid}", "items": items},
                task_types={"codemod"},
                max_dispatches=len(items),
                dry_run=False,
            )
            decision = dict(rollout.get("decision") or {})
            assignments = [a for a in decision.get("assignments") or [] if isinstance(a, dict)]
            prompts = {item["target"]: item["prompt"] for item in items}
            if run_fn is None and assignments:
                # The range lane's own fail-closed linked-PR check, immediately before launch.
                import range_lane_rollout

                assignments, rejected = range_lane_rollout._guard_assignments_for_launch(
                    assignments
                )
                range_lane_rollout._release_rejected_claims(rejected)
            for assignment in assignments:
                assignment["prompt"] = prompts.get(
                    assignment.get("target"), assignment.get("prompt")
                )
                assignment["capability_ids"] = list(
                    dict.fromkeys(
                        [
                            cid_
                            for cid_ in assignment.get("capability_ids") or []
                            if cid_ != RANGE_CAPABILITY_ID  # retired 2026-12-23; its library stays
                        ]
                        + [CAPABILITY_ID]
                    )
                )
            if not rollout.get("eligible") or not assignments:
                return {
                    "launched": [],
                    "blocked": rollout.get("blocked_reasons") or ["no assignment"],
                    "campaign": str(path),
                }
            if run_fn is None:
                import dispatcher

                def run_fn(d: dict) -> dict:
                    return dispatcher.run(d, dry_run=False)

            # One target at a time, each launch committed as it happens. The whole half used to run as ONE
            # `run_fn(decision)`: on 2026-12-12 it launched Counter_Risk#1313, then raised recording the
            # next target's decision, and the exception took the launch report with it, so the trial
            # recorded its only range-arm delivery as `dispatch_failed`. Now an exception belongs to
            # the target that raised it, and a launch is on record before the next target starts.
            failed: list[dict] = []
            skipped: list[dict] = []
            for assignment in assignments:
                target = str(assignment.get("target"))
                try:
                    got = run_fn({**decision, "assignments": [assignment]}) or {}
                except Exception as exc:  # noqa: BLE001 - this target's failure alone
                    failed.append({"target": target, "error": f"{type(exc).__name__}: {exc}"[:300]})
                    continue
                hits = [r for r in got.get("launched") or [] if str(r.get("target")) == target]
                if not hits:
                    reasons = [str(s.get("reason")) for s in got.get("skipped") or [] if s]
                    skipped.append(
                        {"target": target, "reason": "; ".join(reasons) or "not_launched"}
                    )
                    continue
                row = {
                    "target": target,
                    "agent": hits[0].get("agent") or assignment.get("agent"),
                    "run_id": hits[0].get("run_id"),
                }
                row["recorded"] = record_launch(conn, cid, row)
                launched.append(row)
            # Opener-core can run outside `orchestrate.sh` with `ORCH_CAPABILITY_HEARTBEATS` unset.
            # Only a confirmed launch bypasses the gate so its heartbeats reach the ledger.
            try:
                import capabilities

                capabilities.production_heartbeat(
                    CAPABILITY_ID,
                    "invocation",
                    ref=f"campaign-trial:{cid}",
                    metadata={"source": "campaign_trial", "dispatched": len(launched)},
                    require_env=not launched,
                )
            except Exception:  # noqa: BLE001 - the heartbeat never blocks a launched dispatch
                pass
            return {
                "launched": launched,
                "failed": failed,
                "skipped": skipped,
                "campaign": str(path),
                "released_claims": released_claims,
            }
        finally:
            done = {str(row.get("target")) for row in launched}
            for item in items:
                if item["target"] in done:
                    continue
                try:
                    if release_unlaunched_fn(item["target"]):
                        released_claims.append(item["target"])
                except Exception:  # noqa: BLE001 - never mask the raise or the report it follows
                    pass
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------- outcome reader


_ROUNDS_SQL = "SELECT COUNT(*) FROM runs WHERE target IN ({})"


def _brain_rounds(targets: list[str]) -> int | None:
    import feedback

    if not feedback.DB_PATH.exists():
        return None
    try:
        with closing(
            sqlite3.connect(feedback.DB_PATH.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            row = db.execute(_ROUNDS_SQL.format(",".join("?" for _ in targets)), targets).fetchone()
            return int(row[0])
    except sqlite3.Error:
        return None


def member_outcome(
    target: str,
    filed_ts: int,
    *,
    gh: Callable[[list[str]], Any] = _gh_json,
    rounds_fn: Callable[[list[str]], int | None] = _brain_rounds,
) -> dict[str, Any]:
    """One member's outcome. A field that cannot be read is None (unmeasured), never 0."""
    repo, number = target.rsplit("#", 1)
    out: dict[str, Any] = {"target": target}
    try:
        issue = gh(["issue", "view", number, "--repo", repo, "--json", "state,createdAt,closedAt"])
        closed = _ts(issue.get("closedAt")) if issue.get("closedAt") else None
        filed = _ts(issue.get("createdAt")) or filed_ts
        out["closed"] = closed is not None
        out["hours_to_close"] = round((closed - filed) / 3600, 2) if closed else None
    except Exception:  # noqa: BLE001
        out["closed"] = None
        out["hours_to_close"] = None
    prs: list[dict] | None
    try:
        listed = gh(
            [
                "pr",
                "list",
                "--repo",
                repo,
                "--state",
                "all",
                "--limit",
                "100",
                "--search",
                f"#{number} in:body",
                "--json",
                "number,state,closingIssuesReferences",
            ]
        )
        prs = [
            p
            for p in listed or []
            if any(int(i.get("number") or 0) == int(number) for i in p["closingIssuesReferences"])
        ]
    except Exception:  # noqa: BLE001
        prs = None
    out["linked_prs"] = None if prs is None else len(prs)
    out["closed_unmerged"] = None if prs is None else sum(1 for p in prs if p["state"] == "CLOSED")
    pr_targets = [] if prs is None else [f"{repo}#{p['number']}" for p in prs]
    out["rounds"] = rounds_fn([target, *pr_targets]) if prs is not None else None
    ref = re.compile(rf"(?:{re.escape(repo)})?#{number}\b")
    try:
        cited = gh(
            [
                "issue",
                "list",
                "--repo",
                repo,
                "--state",
                "all",
                "--limit",
                "100",
                "--search",
                f'"#{number}" in:body',
                "--json",
                "number,createdAt,body",
            ]
        )
        out["repairs"] = sum(
            1
            for i in cited or []
            if int(i["number"]) != int(number)
            and _ts(i.get("createdAt")) >= filed_ts
            and ref.search(i.get("body") or "")
        )
    except Exception:  # noqa: BLE001
        out["repairs"] = None
    return out


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 2) if values else None


def compare(rows: list[dict], *, now: int, first_ts: int) -> dict[str, Any]:
    """Range vs usual: median hours to close, rounds per issue, repairs, closed-unmerged PRs."""
    arms: dict[str, Any] = {}
    for arm in ARMS:
        mine = [r for r in rows if r.get("arm") == arm]
        hours = [float(r["hours_to_close"]) for r in mine if r.get("hours_to_close") is not None]
        rounds = [int(r["rounds"]) for r in mine if r.get("rounds") is not None]

        def total(field: str, group: list[dict] = mine) -> int | None:
            vals: list[Any] = [r.get(field) for r in group]
            if any(v is None for v in vals):
                return None
            return sum(int(v) for v in vals)

        arm_stats: dict[str, Any] = {
            "issues": len(mine),
            "closed": sum(1 for r in mine if r.get("closed")),
            "closures_unread": sum(1 for r in mine if r.get("closed") is None),
            "median_hours_to_close": _median(hours),
            "rounds_per_issue": round(sum(rounds) / len(rounds), 2) if rounds else None,
            "rounds_unmeasured": len(mine) - len(rounds),
            "repairs": total("repairs"),
            "closed_unmerged_prs": total("closed_unmerged"),
        }
        if arm == "range":
            if mine and all("events" in r for r in mine):
                ev_lists = [list(r.get("events") or ()) for r in mine]
                dispatched_hours = [
                    float(r["hours_to_close"])
                    for r, evs in zip(mine, ev_lists)
                    if r.get("hours_to_close") is not None and "dispatched" in evs
                ]
                arm_stats.update(
                    {
                        "dispatched": sum(1 for evs in ev_lists if "dispatched" in evs),
                        "never_dispatched": sum(1 for evs in ev_lists if "dispatched" not in evs),
                        "stalled": sum(1 for evs in ev_lists if "range_stalled" in evs),
                        "released": sum(1 for evs in ev_lists if "released" in evs),
                        "dispatch_failed": sum(1 for evs in ev_lists if "dispatch_failed" in evs),
                        "dispatch_blocked": sum(1 for evs in ev_lists if "dispatch_blocked" in evs),
                        "dispatch_unknown": sum(1 for evs in ev_lists if "dispatch_unknown" in evs),
                        "dispatched_median_hours_to_close": _median(dispatched_hours),
                    }
                )
            elif not mine:
                arm_stats.update(
                    {
                        "dispatched": 0,
                        "never_dispatched": 0,
                        "stalled": 0,
                        "released": 0,
                        "dispatch_failed": 0,
                        "dispatch_blocked": 0,
                        "dispatch_unknown": 0,
                        "dispatched_median_hours_to_close": None,
                    }
                )
            else:
                arm_stats.update(
                    {
                        "dispatched": None,
                        "never_dispatched": None,
                        "stalled": None,
                        "released": None,
                        "dispatch_failed": None,
                        "dispatch_blocked": None,
                        "dispatch_unknown": None,
                        "dispatched_median_hours_to_close": None,
                    }
                )
        arms[arm] = arm_stats
    all_closed = bool(rows) and all(r.get("closed") for r in rows)
    complete = all_closed or now - first_ts >= READ_AFTER_S
    return {
        "arms": arms,
        "complete": complete,
        "completion": "all closed" if all_closed else ("30 days" if complete else "pending"),
    }


def read(
    cid: str | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    now: int | None = None,
    outcome_fn: Callable[[str, int], dict] | None = None,
) -> dict[str, Any]:
    """The trial read: every recorded campaign (or one), its arms and its comparison."""
    now_i = int(time.time() if now is None else now)
    own = conn is None
    conn = conn or connect()
    try:
        rows = members(conn, cid)
        ev = effective_events(events(conn, cid))
    finally:
        if own:
            conn.close()
    outcome_fn = outcome_fn or (lambda target, filed: member_outcome(target, filed))
    by_cid: dict[str, list[dict]] = {}
    for m in rows:
        by_cid.setdefault(m["campaign_id"], []).append(m)
    out = []
    for campaign, group in sorted(by_cid.items()):
        joined = []
        for m in group:
            got = outcome_fn(m["target"], int(m["filed_ts"]))
            got["arm"] = m["arm"]
            got["events"] = [
                e["event"]
                for e in ev
                if e["campaign_id"] == campaign and e["target"] == m["target"]
            ]
            joined.append(got)
        first = min(int(m["first_ts"]) for m in group)
        out.append(
            {
                "campaign_id": campaign,
                "title": group[0]["title"],
                "first_ts": first,
                "members": joined,
                **compare(joined, now=now_i, first_ts=first),
            }
        )
    stop = _ts(STOP_RULE + "T00:00:00")
    return {
        "campaigns": out,
        "stop_rule": STOP_RULE,
        "status": (
            "no campaign arrived"
            if not out and now_i >= stop
            else ("waiting for a campaign" if not out else "trial recorded")
        ),
    }


# THE BAR (owner decision 2026-12-25). In each of the next three batches the recipe side must close
# faster than the usual side with no more repairs; one miss, or fewer than three batches by STOP_RULE,
# retires the recipe. Both sides are read whole, as they were drawn: a recipe issue that never launched
# still counts on the recipe side. A batch where NOTHING launched tested nothing: it is named, not scored.
BAR_FROM = 1798156800  # 2026-12-25T00:00Z
BAR_BATCHES = 3


def bar_stop() -> int:
    """The end of STOP_RULE's own day: a batch assigned after it is not one of the three."""
    return _ts(STOP_RULE + "T00:00:00") + 86_400


def batch_verdict(camp: Mapping[str, Any]) -> tuple[str, str]:
    """(verdict, line) for one batch of `read`: met, not_met, never_launched, open or unread."""
    ours, usual = camp["arms"]["range"], camp["arms"]["usual"]
    hours = (ours["median_hours_to_close"], usual["median_hours_to_close"])
    repairs = (ours["repairs"], usual["repairs"])
    line = (
        f"{camp['campaign_id']}: {hours[0]} h against {hours[1]} h, repairs {repairs[0]} against "
        f"{repairs[1]}, launched {ours['dispatched']} of {ours['issues']}"
    )
    if ours["dispatched"] == 0:
        return "never_launched", line
    if not camp["complete"]:
        return "open", line
    if None in repairs or ours["closures_unread"] or usual["closures_unread"]:
        return "unread", line
    # Every issue was read: a side with none closed 30 days on is slower than one that closed some.
    faster = hours[0] is not None and (hours[1] is None or hours[0] < hours[1])
    return ("met" if faster and repairs[0] <= repairs[1] else "not_met"), line


def batch_verdicts(
    db: Path | None = None,
    *,
    now: int,
    since: int,
    outcome_fn: Callable[[str, int], dict] | None = None,
) -> list[dict[str, Any]]:
    """Every batch assigned in [since, now], oldest first, with its verdict. Brain read-only; GitHub is
    read for those batches alone. Raises when either cannot be read."""
    import feedback

    path = Path(db or feedback.DB_PATH)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"campaign_trial_members", "campaign_trial_events"} <= names:
            return []
        assigned: dict[str, int] = {}
        for m in members(conn):
            cid, ts = m["campaign_id"], int(m["assigned_ts"])
            assigned[cid] = min(assigned.get(cid, ts), ts)
        out = []
        for cid, ts in sorted(assigned.items(), key=lambda item: item[1]):
            if not since <= ts <= now:
                continue
            for camp in read(cid, conn=conn, now=now, outcome_fn=outcome_fn)["campaigns"]:
                verdict, line = batch_verdict(camp)
                out.append(
                    {"campaign_id": cid, "assigned_ts": ts, "verdict": verdict, "line": line}
                )
    return out


def bar_reading(batches: list[dict], *, now: int) -> dict[str, str]:
    """The owner's test on the first BAR_BATCHES batches that launched."""
    batches = [b for b in batches if b["assigned_ts"] < bar_stop()]
    scored = [b for b in batches if b["verdict"] != "never_launched"][:BAR_BATCHES]
    met = sum(b["verdict"] == "met" for b in scored)
    line = (
        f"batches that met the bar {met} of {BAR_BATCHES} (scored {len(scored)}, never launched "
        f"{sum(b['verdict'] == 'never_launched' for b in batches)}): "
        + ("; ".join(f"{b['line']} {b['verdict']}" for b in batches) or "no batch yet")
    )
    if any(b["verdict"] == "not_met" for b in scored):
        return {"state": "fail", "line": line}
    if met == BAR_BATCHES:
        return {"state": "pass", "line": line}
    if any(b["verdict"] == "unread" for b in scored):
        return {"state": "unmeasured", "line": line}
    return {"state": "fail" if now >= bar_stop() else "waiting", "line": line}


def format_read(result: dict) -> str:
    lines = [f"campaign trial: {result['status']} (stop rule {result['stop_rule']})"]
    for camp in result["campaigns"]:
        lines.append(
            f"{camp['campaign_id']} '{camp['title']}': {camp['completion']}"
            + ("" if camp["complete"] else " (not yet readable)")
        )
        for arm in ARMS:
            a = camp["arms"][arm]
            extra = ""
            if arm == "range" and a.get("dispatched") is not None:
                extra = (
                    f"; dispatched {a['dispatched']}, never dispatched {a['never_dispatched']}, "
                    f"stalled {a['stalled']}, released {a['released']}, dispatch failed "
                    f"{a.get('dispatch_failed')}, launch unknown {a.get('dispatch_unknown')}"
                )
                if a["issues"] and a["dispatched"] == 0:
                    extra += " [WARNING: no range member dispatched]"
            lines.append(
                f"  {arm}: {a['issues']} issues, {a['closed']} closed; median hours to close "
                f"{a['median_hours_to_close']}; rounds per issue {a['rounds_per_issue']}"
                f" ({a['rounds_unmeasured']} unmeasured); repairs {a['repairs']}; closed-unmerged "
                f"PRs {a['closed_unmerged_prs']}{extra}"
            )
    return "\n".join(lines)


def launch_run_ids(detail: Any) -> list[str]:
    """The run ids a `dispatched` event names: the launch row's own `run_id`, or the live claim a
    lost report was reconciled from (`reconciled.run_id`). Empty when the event names none."""
    if not isinstance(detail, dict):
        return []
    found = [detail.get("run_id")]
    reconciled = detail.get("reconciled")
    if isinstance(reconciled, dict):
        found.append(reconciled.get("run_id"))
    return [str(r) for r in dict.fromkeys(found) if isinstance(r, str) and r]


# A launch whose event names no run id is joined to the range lane's codemod run on the same target
# recorded within this distance of the event (the 2026-12-12 correction was written 49 s after it).
LAUNCH_RUN_JOIN_S = 900


def _launches(conn: sqlite3.Connection, ev: list[dict], since: int, now: int) -> dict[str, Any]:
    """The range lane's launches in the window, from the trial's own launch record.

    `launched`: range members with an effective `dispatched` event in the window. `pushed`: those
    whose launched run pushed a branch (`run_pushes`, written by the reflog reader when the run
    completes, a component other than this trial): the first result a consumer can use. A run
    still working has not pushed yet, so `pushed` lags `launched`. `run_ids` per target, for the
    monitor's per-run join."""
    run_ids: dict[str, list[str]] = {}
    for e in ev:
        if e["event"] != "dispatched" or not since <= int(e["ts"]) <= now:
            continue
        ids = launch_run_ids(_detail(e))
        if not ids:
            ids = [
                str(r[0])
                for r in conn.execute(
                    "SELECT run_id FROM runs WHERE target=? AND task_type='codemod' "
                    "AND ts BETWEEN ? AND ?",
                    (
                        e["target"],
                        int(e["ts"]) - LAUNCH_RUN_JOIN_S,
                        int(e["ts"]) + LAUNCH_RUN_JOIN_S,
                    ),
                )
            ]
        run_ids.setdefault(str(e["target"]), [])
        run_ids[str(e["target"])] = list(dict.fromkeys(run_ids[str(e["target"])] + ids))
    pushed = 0
    for ids in run_ids.values():
        if not ids:
            continue
        marks = ",".join("?" for _ in ids)
        hit = conn.execute(
            f"SELECT 1 FROM run_pushes WHERE run_id IN ({marks}) AND status='read' "
            "AND COALESCE(branches_json, '[]') NOT IN ('[]', '') LIMIT 1",
            ids,
        ).fetchone()
        pushed += hit is not None
    return {"launched": len(run_ids), "pushed": pushed, "run_ids": run_ids}


def value_chain_counts(db: Path, *, now: int, window_s: int) -> dict[str, Any] | None:
    """For the value-chain monitor and lane_hooks: enabled screen runs, campaigns detected, and
    campaigns dispatched in the window, read from the Brain READ-ONLY. None when the Brain cannot
    be read (unmeasured, never 0). A Brain without the trial's tables has had no screen runs yet:
    `screen_runs: 0`, so callers distinguish an unwired detector from zero campaigns.

    Also the range-arm members in the window (`range_members`, the range lane's campaign situations)
    and the range lane's per-member launches (`launched`, `pushed`, `launch_run_ids`; see
    `_launches`): the codemod-campaign row's usable step and the range-lane-rollout row's
    invocation and usable steps (2026-12-13). A Brain without `runs`/`run_pushes` cannot say
    whether a launch pushed: `pushed` is None then, never 0."""
    now_i = int(now)
    since = now_i - window_s
    try:
        with closing(sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            tables = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            screen_runs = (
                int(
                    conn.execute(
                        "SELECT COUNT(*) FROM campaign_trial_screens "
                        "WHERE enabled=1 AND ts BETWEEN ? AND ?",
                        (since, now_i),
                    ).fetchone()[0]
                )
                if "campaign_trial_screens" in tables
                else 0
            )
            if not {"campaign_trial_members", "campaign_trial_events"} <= tables:
                return {
                    "screen_runs": screen_runs,
                    "detected": 0,
                    "dispatched": 0,
                    "range": 0,
                    "usual": 0,
                    "range_members": [],
                    "launched": 0,
                    "pushed": 0,
                    "launch_run_ids": {},
                }
            rows = members(conn)
            ev = effective_events(events(conn))
            if {"runs", "run_pushes"} <= tables:
                launches: dict[str, Any] = _launches(conn, ev, since, now_i)
            else:
                launched = {
                    e["target"]
                    for e in ev
                    if e["event"] == "dispatched" and since <= int(e["ts"]) <= now_i
                }
                launches = {
                    "launched": len(launched),
                    "pushed": None,
                    "run_ids": {t: launch_run_ids(None) for t in launched},
                }
    except (sqlite3.Error, OSError):
        return None
    detected = {m["campaign_id"] for m in rows if since <= int(m["assigned_ts"]) <= now_i}
    dispatched = {
        e["campaign_id"] for e in ev if e["event"] == "dispatched" and since <= e["ts"] <= now_i
    }
    in_window = [m for m in rows if m["campaign_id"] in detected]
    return {
        "screen_runs": screen_runs,
        "detected": len(detected),
        "dispatched": len(dispatched),
        **{arm: sum(1 for m in in_window if m["arm"] == arm) for arm in ARMS},
        "range_members": sorted({m["target"] for m in in_window if m["arm"] == "range"}),
        "launched": launches["launched"],
        "pushed": launches["pushed"],
        "launch_run_ids": launches["run_ids"],
    }


# ---------------------------------------------------------------- history (validation) and CLI


def search_history(days: int, *, gh: Callable[[list[str]], Any] = _gh_json) -> list[dict]:
    """Every issue filed in the owner's repos in the last `days`, in 3-day slices (the search API
    returns at most 1000 per query; a full slice raises rather than undercounting)."""
    end = time.time()
    start = end - days * 86400
    out: list[dict] = []
    cursor = start
    while cursor < end:
        stop = min(cursor + 3 * 86400, end)
        span = (
            time.strftime("%Y-%m-%d", time.gmtime(cursor))
            + ".."
            + time.strftime("%Y-%m-%d", time.gmtime(stop - 1))
        )
        rows = gh(
            [
                "search",
                "issues",
                "--owner",
                "stranske",
                "--created",
                span,
                "--limit",
                "1000",
                "--json",
                "repository,number,title,labels,createdAt,closedAt,state,author",
            ]
        )
        if len(rows or []) >= 1000:
            raise RuntimeError(f"search slice {span} is full: history would be incomplete")
        out += rows or []
        cursor = stop
    return out


def _history_failure(exc: BaseException) -> str:
    """One line naming why the issue search did not answer; never a traceback."""
    if isinstance(exc, subprocess.CalledProcessError):
        tail = [ln for ln in str(exc.stderr or exc.stdout or "").splitlines() if ln.strip()][-1:]
        return f"gh search exited {exc.returncode}" + (f" ({tail[0][:160]})" if tail else "")
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"gh search timed out after {exc.timeout}s"
    return f"{type(exc).__name__}: {str(exc)[:160]}"


def history_report(
    issues: list[dict], known: Iterable[str] = (), *, since_ts: int = 0
) -> dict[str, Any]:
    if since_ts:
        issues = [i for i in issues if _ts(i.get("createdAt")) >= since_ts]
    found = detect(issues)
    known_keys = {normalise_title(k) for k in known}
    camps = [
        {
            "campaign_id": c["campaign_id"],
            "title": c["title"],
            "repos": c["repos"],
            "outside_fleet": c["outside_fleet"],
            "first": time.strftime("%Y-%m-%d", time.gmtime(c["first_ts"])),
            "known": c["title_key"] in known_keys,
        }
        for c in found["campaigns"]
    ]
    return {
        "issues": len(issues),
        "campaigns": camps,
        "known_detected": sum(1 for c in camps if c["known"]),
        "false_positives": sum(1 for c in camps if not c["known"]),
        "excluded_groups": excluded_groups(issues),
    }


# The adjudicated fleet campaigns of the 90 days to 2026-12-09 (each read from GitHub: one change,
# one issue per repo, filed in one burst). A detected group outside this list is a false positive
# until it is adjudicated here; `history` prints it as such.
KNOWN_CAMPAIGNS = (
    "[P2] Raise the Python floor from 3.12 to 3.13 (requires-python, tool targets, lock command)",
    "[P2] CI still tests Python 3.12: move matrix and coverage runtimes to 3.13/3.14 "
    "(not delivered by consumer sync)",
    # Orchestrator#435's own add-only campaign (codemod_lane.file_targets), 2026-10-06, 6 repos.
    "[P2] Ignore tool caches and coverage artifacts (fleet codemod campaign)",
    # The Workflows#3399 fork-Gate fix, filed per repo 2026-09-24..28 under three title variants;
    # the detector sees two groups (3 + 8 repos); the third variant has 2 repos.
    "[P1] Fork PR Gate should preserve verdict when commit-status token is read-only",
    "Allow fork Gate to report verdict when status token is read-only",
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    hist = sub.add_parser("history", help="run the detector on the fleet's issue history")
    hist.add_argument("--days", type=int, default=90)
    hist.add_argument("--issues-json", type=Path, help="read issues from a file instead of GitHub")
    hist.add_argument("--json", action="store_true")
    hist.add_argument(
        "--since-days", type=int, default=0, help="also report only issues filed in the last N days"
    )
    disp = sub.add_parser("dispatch", help="run the range lane for range members (screen calls it)")
    disp.add_argument("--campaign", required=True)
    disp.add_argument("--target", action="append", required=True)
    rd = sub.add_parser("read", help="the trial comparison, range vs usual")
    rd.add_argument("--campaign")
    rd.add_argument("--json", action="store_true")
    sub.add_parser("status", help="recorded members and events (no GitHub read)")
    args = parser.parse_args(argv)

    if args.cmd == "history":
        try:
            issues = (
                json.loads(args.issues_json.read_text())
                if args.issues_json
                else search_history(args.days)
            )
        except (
            subprocess.CalledProcessError,
            subprocess.TimeoutExpired,
            OSError,
            ValueError,
            RuntimeError,
        ) as exc:
            # A refused or failed search (HTTP 403 secondary rate limit, timeout, bad JSON) leaves
            # the history UNMEASURED. It used to escape as a traceback, which reads as a broken
            # detector rather than a missing reading. Exit 2: not a result, not a crash.
            why = _history_failure(exc)
            if args.json:
                print(json.dumps({"status": "unmeasured", "reason": why}, indent=2))
            else:
                print(f"[{args.days}d] history unmeasured: {why}")
            return 2
        reports = {f"{args.days}d": history_report(issues, KNOWN_CAMPAIGNS)}
        if args.since_days:
            since = int(time.time()) - args.since_days * 86400
            reports[f"{args.since_days}d"] = history_report(issues, KNOWN_CAMPAIGNS, since_ts=since)
        if args.json:
            print(json.dumps(reports, indent=2))
            return 0
        for span, report in reports.items():
            print(
                f"[{span}] {report['issues']} issues; campaigns {len(report['campaigns'])} "
                f"(adjudicated true {report['known_detected']}, false positives "
                f"{report['false_positives']}); excluded >=3-repo groups "
                f"{report['excluded_groups']}"
            )
            for c in report["campaigns"]:
                tag = "true" if c["known"] else "FALSE POSITIVE"
                beyond = (
                    f" (+{len(c['outside_fleet'])} outside the fleet: "
                    f"{', '.join(c['outside_fleet'])})"
                    if c["outside_fleet"]
                    else ""
                )
                print(f"  {c['first']} {c['repos']:>2} fleet repos{beyond} [{tag}] {c['title']}")
        return 0
    if args.cmd == "dispatch":
        # An exception that reaches here was raised before any launch: dispatch_range runs each
        # target in its own try and commits each launch as it happens. So it is reported as this
        # attempt's error (every target `dispatch_failed`), never as a traceback with exit 1, which
        # screen must read as a LOST report (2026-12-12: an OverflowError escaped this way).
        try:
            print(json.dumps(dispatch_range(args.campaign, list(args.target))))
        except Exception as exc:  # noqa: BLE001 - see above
            print(json.dumps({"launched": [], "error": f"{type(exc).__name__}: {exc}"}))
        return 0
    if args.cmd == "read":
        result = read(args.campaign)
        print(json.dumps(result, indent=2) if args.json else format_read(result))
        return 0
    with closing(connect()) as conn:
        print(json.dumps({"members": members(conn), "events": events(conn)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
