#!/usr/bin/env python3
"""Follow-up issues for the medium and high findings of after-merge reviews that PASSED (#2168).

`adversarial.file_followup` files what a BLOCKED review found. What a passing review found beside its
verdict was stored and read by nobody: 52 of 115 passing reviews on 2026-12-28 carried such a finding,
and 36 of 48 checked by another model were real.

`adversarial_sweep` calls `step()` once an hour. For each merge with such a finding it checks that the
named line is still on main, that no open issue names the same file and line, and that the second
reader does not file it; then it files one issue. What fails a check is stored with the reason.

Latched-gate answers. (1) The daily limit falls with the clock; the brake lifts when five of the last
ten closed issues were repaired. (2) The brake never goes to zero, so new results can always lift it.
(3) What is counted as waiting is what `step()` files from: one list. (4) Drained it prints `waiting 0,
can be filed now 0`. A merge not filed within KEEP_S leaves the list as too old, and is counted.

Nearest: adversarial_sweep.py - that one starts reviews; this one files what a finished, passing review found.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import adversarial
import fleet_shapes

STATE_FILE = "adversarial-pass-followups.json"
SEVERITIES = ("high", "medium")  # low ones are not filed: nobody has checked how many are true
DAY_S = 86400
PER_DAY = 5
SLOW_PER_DAY = 1
KEEP_S = 7 * DAY_S
JUDGED = 10  # the brake reads how this many closed issues ended ...
NEEDED = 5  # ... and slows the filing while fewer than this many were repaired
EXAMINED_PER_STEP = 10  # each costs up to four GitHub reads
RETRY_AFTER_S = 12 * 3600  # what could not be read goes behind the others for this long

Gh = Callable[[list[str]], Any]
NAMED_LINE = re.compile(r"([A-Za-z0-9_.][\w./-]*\.[A-Za-z]\w*):(\d+)")


class Unread(Exception):
    """GitHub did not answer. Never read as "gone" or as "no such issue"."""


def _gh(cmd: list[str]) -> Any:
    return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)


def findings(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The medium and high findings of a stored review. `by_reviewer` holds ONE finding for each
    reviewer, the verdict itself; `blockers` leaves the medium ones out."""
    return [
        {**entry, "reviewer": reviewer}
        for reviewer, entry in (result.get("by_reviewer") or {}).items()
        if isinstance(entry, dict)
        and str(entry.get("severity") or "").strip().lower() in SEVERITIES
        and str(entry.get("finding") or "").strip()
    ]


def passed_reviews(state_dir: Path) -> dict[str, dict[str, Any]]:
    """Each merge whose newest stored review passed with such a finding, by the review's key."""
    newest: dict[str, tuple[float, str, dict[str, Any]]] = {}
    folder = state_dir / adversarial.PANEL_ARTIFACT_DIR
    for path in sorted(folder.glob("*.json")) if folder.exists() else ():
        if path.name.endswith(".followup.json"):
            continue
        doc = json.loads(path.read_text(encoding="utf-8"))
        at, target = float(doc.get("recorded_at") or 0), str(doc["target"])
        if target not in newest or at > newest[target][0]:
            newest[target] = (at, path.stem, doc)
    out = {}
    for target, (at, key, doc) in newest.items():
        result = doc.get("result")
        if not isinstance(result, dict) or str(result.get("verdict") or "").upper() != "PASS":
            continue
        if found := findings(result):
            out[key] = {
                "target": target,
                "head": str(result.get("evaluated_head") or doc["head"]),
                "at": at,
                "findings": found,
                "result": result,
            }
    return out


def _file_at(gh: Gh, repo: str, path: str, ref: str) -> str | None:
    """The file's text at `ref`; None when it is not there."""
    url = f"repos/{repo}/contents/{path}?ref={ref}"
    got = gh(["gh", "api", "-H", "Accept: application/vnd.github.raw", url])
    if got.returncode == 0:
        return got.stdout
    if "HTTP 404" in (got.stderr or ""):
        return None
    raise Unread(f"{repo}/{path} at {ref[:7]}")


def _open_issues(gh: Gh, repo: str) -> list[dict[str, Any]]:
    cmd = ["gh", "issue", "list", "-R", repo, "--state", "open", "--limit", "1000"]
    got = gh([*cmd, "--json", "number,body"])
    try:
        rows = json.loads(got.stdout) if got.returncode == 0 else None
    except ValueError:
        rows = None
    if not isinstance(rows, list):
        raise Unread(f"open issues of {repo}")
    return rows


def why_not(
    finding: Mapping[str, Any], review: Mapping[str, Any], *, gh: Gh, issues: list[dict[str, Any]]
) -> str | None:
    """Why this finding is not filed, or None when it is. Raises Unread when GitHub does not say."""
    repo, _, number = str(review["target"]).partition("#")
    named = NAMED_LINE.search(str(finding["finding"]))
    if not named or ".." in named[1].split("/"):
        return "names no file and line"
    path, line = named[1], int(named[2])
    before = _file_at(gh, repo, path, review["head"])
    if before is None:
        # "runner.py:393" for a file deeper in the tree: the merge's own files say which.
        got = gh(
            ["gh", "api", "--paginate", f"repos/{repo}/pulls/{number}/files", "-q", ".[].filename"]
        )
        if got.returncode != 0:
            raise Unread(f"files of {review['target']}")
        same = [name for name in got.stdout.split("\n") if name.endswith("/" + path)]
        if len(same) != 1:
            return f"{path} was not found in the reviewed code"
        path = same[0]
        before = _file_at(gh, repo, path, review["head"])
    lines = (before or "").split("\n")[max(line - 1, 0) : line + 4]
    code = next((text.strip() for text in lines if text.strip()), None)
    if code is None:
        return f"{path}:{line} is not in the reviewed code"
    now = _file_at(gh, repo, path, "HEAD")  # the default branch, whatever its name
    if now is None or code not in {text.strip() for text in now.split("\n")}:
        return f"the code at {path}:{line} is no longer on main"
    mention = re.compile(re.escape(f"{path}:{line}") + r"(?!\d)")
    for issue in issues:
        if mention.search(str(issue.get("body") or "")):
            return f"open issue #{issue.get('number')} names {path}:{line}"
    return None


def _second_reader_findings(key: str, state_dir: Path) -> list[dict[str, Any]]:
    """The findings `adversarial.file_second_reader_followup` has filed or will file for this head."""
    path = adversarial._second_reader_record_path(key, state_dir=state_dir)
    if not path.exists():
        return []
    doc = json.loads(path.read_text(encoding="utf-8"))
    return [
        row
        for row in doc.get("second_findings") or []
        if isinstance(row, dict)
        and str(row.get("severity") or "").strip().lower() in adversarial.VETO_SEVERITIES
    ]


def read_endings(items: Mapping[str, dict[str, Any]], *, gh: Gh) -> bool:
    """Store how each filed issue ended: closed by a merged change, or not. False when unread. An issue
    that GitHub says does not exist (deleted, moved) is stored as gone and not asked for again."""
    by_repo: dict[str, dict[int, dict[str, Any]]] = {}
    for item in items.values():
        if item["status"] == "filed" and "ended" not in item and "gone" not in item:
            by_repo.setdefault(item["target"].split("#")[0], {})[item["issue"]] = item
    complete = True
    for repo, open_ones in by_repo.items():
        owner, _, name = repo.partition("/")
        fields = (
            "{state closedAt closedByPullRequestsReferences(first:10,includeClosedPrs:true)"
            "{nodes{merged}}}"
        )
        asked = " ".join(f"i{number}:issue(number:{number}){fields}" for number in open_ones)
        query = f'query{{repository(owner:"{owner}",name:"{name}"){{{asked}}}}}'
        got = gh(["gh", "api", "graphql", "-f", f"query={query}"])
        try:  # with one issue missing gh exits 1 and still prints the others
            answer = json.loads(got.stdout)
            rows = answer["data"]["repository"]
            missing = {
                (e.get("path") or [None])[-1]
                for e in answer.get("errors") or []
                if e.get("type") == "NOT_FOUND"
            }
            for number, item in open_ones.items():
                row = rows[f"i{number}"]
                if row is None and f"i{number}" in missing:
                    item["gone"] = True
                elif row is None:
                    complete = False
                elif row["state"] == "CLOSED":
                    by = row["closedByPullRequestsReferences"]["nodes"]
                    item["ended"] = {
                        "at": row["closedAt"],
                        "repaired": any(p["merged"] for p in by),
                    }
        except (AttributeError, KeyError, TypeError, ValueError):
            complete = False
    return complete


def daily_limit(items: Mapping[str, dict[str, Any]], *, read: bool) -> tuple[int, str | None]:
    """(issues a day, why fewer than PER_DAY)."""
    if not read:
        return SLOW_PER_DAY, "filing slowed: how the filed issues ended could not be read"
    ended = sorted((i["ended"] for i in items.values() if "ended" in i), key=lambda e: e["at"])
    repaired = sum(e["repaired"] for e in ended[-JUDGED:])
    if len(ended) < JUDGED or repaired >= NEEDED:
        return PER_DAY, None
    return SLOW_PER_DAY, f"filing slowed: {repaired} of the last {JUDGED} repaired"


def _file_one(key: str, review: dict[str, Any], state_dir: Path, *, gh: Gh, issues) -> dict:
    """What becomes of one merge: `filed` with its issue, or `left_out` with the reasons. Raises
    when neither is certain; the merge then keeps waiting."""
    second = _second_reader_findings(key, state_dir)
    keep, reasons = [], []
    for finding in review["findings"]:
        if adversarial._finding_matches_any(finding, second):
            reasons.append("the second reader's follow-up covers it")
        elif reason := why_not(finding, review, gh=gh, issues=issues):
            reasons.append(reason)
        else:
            keep.append(finding)
    if not keep:
        return {"status": "left_out", "reasons": reasons}
    outcome = {
        "key": key,
        "verdict": "PASS",
        "reviewed_by": sorted({f["reviewer"] for f in keep}),
        "result": review["result"],
    }
    out = adversarial.file_followup(
        review["target"], review["head"], outcome, gh=gh, close_sources=False, passed_findings=keep
    )
    if type(out.get("issue")) is int:
        return {"status": "filed", "issue": out["issue"], "reasons": reasons}
    raise Unread(str(out.get("error") or out.get("reason") or "not filed"))


def step(
    state_dir: Path, *, now: int, gh: Gh | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """File what the day's limit allows, high before medium, then the newest; report the list."""
    run = gh or _gh
    path = state_dir / STATE_FILE
    try:
        items = dict(json.loads(path.read_text(encoding="utf-8"))["items"])
    except FileNotFoundError:
        items = {}
    reviews = passed_reviews(state_dir)
    known = {item["target"]: key for key, item in items.items()}
    for key, review in reviews.items():
        old = known.get(review["target"])
        if old is None:  # the seven days begin when this step first sees it
            items[key] = {"target": review["target"], "status": "waiting", "seen": now}
        elif old != key and items[old]["status"] == "waiting":  # a newer review takes its place
            items[key] = items.pop(old)
    waiting = {key: item for key, item in items.items() if item["status"] == "waiting"}
    for key, item in list(waiting.items()):
        if now - item["seen"] >= KEEP_S:
            item.update(status="too_old", at=now, reasons=["not filed: too old"])
            del waiting[key]
        elif key not in reviews:
            item.update(
                status="left_out",
                at=now,
                reasons=["a newer review of the merge has no such finding"],
            )
            del waiting[key]
    limit, slowed = daily_limit(items, read=read_endings(items, gh=run))

    def filed_today() -> int:
        return sum(i["status"] == "filed" and now - i["at"] < DAY_S for i in items.values())

    def order(key: str) -> tuple:
        severities = {str(f["severity"]).strip().lower() for f in reviews[key]["findings"]}
        failed_lately = now - waiting[key].get("unread_at", -RETRY_AFTER_S) < RETRY_AFTER_S
        return failed_lately, "high" not in severities, -reviews[key]["at"]

    open_issues: dict[str, list[dict[str, Any]]] = {}
    unread: list[str] = []
    for key in sorted(waiting, key=order)[:EXAMINED_PER_STEP]:
        if dry_run or filed_today() >= limit:
            break
        repo = items[key]["target"].split("#")[0]
        try:
            if repo not in open_issues:
                open_issues[repo] = _open_issues(run, repo)
            done = _file_one(key, reviews[key], state_dir, gh=run, issues=open_issues[repo])
        except (Unread, OSError, ValueError, subprocess.SubprocessError) as exc:
            items[key]["unread_at"] = now
            unread.append(f"{items[key]['target']} ({str(exc)[:120]})")
            continue
        items[key].update(done, at=now)
        del waiting[key]
        # An issue may be on GitHub now: a later crash must not forget it.
        fleet_shapes.write_json_atomic(path, {"items": items})
    if not dry_run:
        fleet_shapes.write_json_atomic(path, {"items": items})
    ended = sorted((i["ended"] for i in items.values() if "ended" in i), key=lambda e: e["at"])
    return {
        "filed_today": filed_today(),
        "limit": limit,
        "slowed": slowed,
        "waiting": len(waiting),
        "can_file_now": min(len(waiting), max(limit - filed_today(), 0)),
        "left_out": sum(i["status"] == "left_out" for i in items.values()),
        "too_old": sum(i["status"] == "too_old" for i in items.values()),
        "first_closed": len(ended[:JUDGED]),
        "first_repaired": sum(e["repaired"] for e in ended[:JUDGED]),
        "unread": unread,
    }


def line(report: Mapping[str, Any]) -> str:
    text = (
        f"findings of passed reviews: filed today {report['filed_today']} of {report['limit']}, "
        f"waiting {report['waiting']}, can be filed now {report['can_file_now']}, left out "
        f"{report['left_out']}, dropped as too old {report['too_old']}, repaired "
        f"{report['first_repaired']} of the first {report['first_closed']} closed"
    )
    if report["slowed"]:
        text += f"; {report['slowed']}"
    if report["unread"]:
        text += f"; could not read {', '.join(report['unread'])}"
    return text
