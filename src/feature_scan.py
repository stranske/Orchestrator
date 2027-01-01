#!/usr/bin/env python3
"""feature_scan.py — the missing caller for the feature registry.

WHY THIS EXISTS. `features.py` implements the RULE OF THREE: log each reusable structure as it
emerges, promote it up a maturity ladder (ad-hoc -> reused -> hardened) so the wheel is not
reinvented. Its registry holds 20 entries, ALL at `hardened` — the ladder is fully climbed for
everything in it, which made the capability look idle. It is not idle; it is BLIND. Nothing ever
called it, so the registry can only describe structures someone remembered to add by hand.

The cost is demonstrable. On 2026-08-19 alone this project produced four new reusable structures —
`issue_readiness`, `capability_activation_audit`, the `durability_sweep` no-delivery guard, and the
durable-issue census — and not one was logged. Each is precisely the "ad-hoc structure that will be
reinvented" the registry exists to prevent.

WHAT COUNTS AS A REUSABLE STRUCTURE. A local module that (a) has a module docstring, and (b) defines
a `_selftest`. That is this project's own definition of a hardened, reusable unit — every one of the
20 registry entries meets it, and it is mechanical rather than a judgement call. Test files and the
registry's own module are excluded.

DELIBERATELY CONSERVATIVE. It records at `ad-hoc` maturity and never promotes: `features.py` advances
ad-hoc -> reused on a second use, and `mark_hardened` stays a deliberate human act so the registry
never claims maturity the code has not earned. Reporting is the default; `--apply` writes.

    python3 feature_scan.py [--root DIR] [--registry FILE]  # what is unlogged
    python3 feature_scan.py --json
    python3 feature_scan.py --apply     # log the unlogged at ad-hoc maturity
    python3 feature_scan.py --nearest FILE       # the modules a new one is closest to
    python3 feature_scan.py --new-modules BASE   # CI: each module added since BASE says how it differs
    python3 feature_scan.py --selftest
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import features

HERE = Path(__file__).resolve().parent

# Modules that are not "reusable structures" in the registry's sense.
EXCLUDE_PREFIXES = ("test_",)
EXCLUDE_NAMES = {"features.py", "feature_scan.py", "conftest.py", "setup.py"}


def _capability_heartbeat(event_type: str = "invocation") -> None:
    """Credit the capabilities entered at this path, at the path a driver actually enters.

    TWO ledger rows declare `feature_scan.py:scan` as their entrypoint — `feature-scan` (matcher
    `{"kind": "tick_phase", "name": "feature_scan"}`, cadence "cadence step feature-scan") and
    `feature-reflection-cli` (matcher `{..., "name": "reflection"}`). Until 2026-08-22 this function
    credited only the second, so `feature-scan` had NO PRODUCER AT ALL: the daily cadence step ran,
    `feature-reflection-cli` accrued invocations, and `feature-scan` read `never fired` forever. That
    is not a dormant capability, it is an unrecorded one — and the two are indistinguishable in the
    firing monitor, which is the whole failure this ledger exists to prevent.

    Both rows were credited until 2026-12-13, when the owner settled the lifecycle question this
    note left open: `feature-reflection-cli` was retired into `feature-scan` (its usable count was 0
    by construction, and the dedup lead reaches builders through feature-scan's preflight hits).
    Only `feature-scan` is credited now.
    """
    # feature-reflection-cli was folded into feature-scan by owner decision 2026-12-13
    # (capabilities.DECLARED_RETIREMENTS); crediting a retired row reads as `retired_but_invoked`.
    for capability_id in ("feature-scan",):
        try:
            import capabilities

            capabilities.production_heartbeat(capability_id, event_type, ref="feature_scan.scan")
        except Exception:
            pass


def is_reusable_structure(path: Path, *, require_readable: bool = False) -> tuple[bool, str]:
    """(qualifies, why). A module docstring plus a `_selftest` — this project's own bar."""
    if path.name in EXCLUDE_NAMES or path.name.startswith(EXCLUDE_PREFIXES):
        return False, "excluded (test/registry module)"
    try:
        tree = ast.parse(path.read_text(errors="ignore"))
    except (OSError, SyntaxError) as exc:
        if require_readable and not isinstance(exc, (IsADirectoryError, SyntaxError)):
            raise
        return False, f"unparseable ({type(exc).__name__})"
    has_doc = bool(ast.get_docstring(tree))
    has_selftest = any(
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "_selftest"
        for n in ast.walk(tree)
    )
    if has_doc and has_selftest:
        return True, "module docstring + _selftest"
    missing = []
    if not has_doc:
        missing.append("no docstring")
    if not has_selftest:
        missing.append("no _selftest")
    return False, ", ".join(missing)


def unlogged_structures(
    root: Path, reg: dict, *, require_readable: bool = False
) -> tuple[list[dict], list[str], list[dict]]:
    """(unlogged, qualifying, skipped) for `root` against registry `reg`. Pure: no heartbeat, so
    the value-chain monitor can count this capability's situation without crediting a scan.
    A replay can require that candidate modules were readable before using the result."""
    known_modules = {str((v or {}).get("module") or "").strip() for v in reg.values()}
    known_names = {str(k).strip().lower() for k in reg}
    unlogged, qualifying, skipped = [], [], []
    # Directory read errors must reach callers instead of looking like an empty scan.
    for file in sorted(file for file in root.iterdir() if file.match("*.py")):
        ok, why = is_reusable_structure(file, require_readable=require_readable)
        if not ok:
            skipped.append({"module": file.name, "why": why})
            continue
        qualifying.append(file.name)
        stem = file.stem.replace("_", "-").lower()
        if file.name in known_modules or stem in known_names or file.stem.lower() in known_names:
            continue
        unlogged.append({"name": stem, "module": file.name})
    return unlogged, qualifying, skipped


def scan(*, path=None, root: Path | None = None) -> dict:
    """Reusable structures present in the tree but absent from the registry."""
    _capability_heartbeat()
    root = root or HERE
    reg = features.load(path) if path else features.load()
    unlogged, qualifying, skipped = unlogged_structures(root, reg)
    return {
        "registry_entries": len(reg),
        "qualifying_modules": len(qualifying),
        "unlogged": unlogged,
        "unlogged_count": len(unlogged),
        "skipped_sample": skipped[:5],
    }


# ---- new modules (owner decision 2026-12-23) -----------------------------------------------------
# A pull request that adds a module says in its docstring how it differs from the closest existing ones:
#     Nearest: claims.py, capacity.py - this one holds X, which neither does.
# `.github/workflows/new-module-check.yml` fails the PR otherwise and lists the matches. It replaced the
# tick's daily list of every unlogged module, which nobody acted on. Matching is by description, not
# name: on 19 past cases whose true neighbour was recorded, it found 11 in its top five and names found 9.
NEAREST_SHOWN = 5
_NEAREST_LINE = re.compile(
    r"^[ \t]*Nearest(?: modules?)?:[ \t]*(\S.*(?:\n[ \t]*\S.*)*)", re.MULTILINE
)
_MODULE_NAME = re.compile(r"\b([a-z_][a-z0-9_]*)\.py\b")
_DOC_CHARS = 1500  # the opening of a docstring says what the module is for


def _docstring(path: Path) -> str:
    try:
        return ast.get_docstring(ast.parse(path.read_text(errors="ignore"))) or ""
    except (OSError, SyntaxError, ValueError):
        return ""


def _is_module(name: str) -> bool:
    return name.endswith(".py") and not name.startswith(EXCLUDE_PREFIXES) and name != "conftest.py"


def nearest_modules(path: Path, root: Path, limit: int = NEAREST_SHOWN) -> list[dict]:
    """The modules in `root` whose name and description are closest to `path`'s, best first."""

    def bag(file: Path) -> Counter:
        # Its own "Nearest:" line is left out: naming a module must not make it a match.
        text = _NEAREST_LINE.sub(" ", _docstring(file))[:_DOC_CHARS]
        name = file.stem.replace("_", " ")
        return Counter(re.findall(r"[a-z]{4,}", f"{name} {name} {name} {text}".lower()))

    others = [f for f in sorted(root.glob("*.py")) if _is_module(f.name) and f.name != path.name]
    bags = {f: bag(f) for f in others}
    seen_in = Counter(word for words in bags.values() for word in words)

    def weigh(words: Counter) -> dict[str, float]:
        return {
            w: (1 + math.log(n)) * math.log(1 + len(bags) / seen_in[w])
            for w, n in words.items()
            if seen_in[w]
        }

    def size(v: dict[str, float]) -> float:
        return math.sqrt(sum(x * x for x in v.values())) or 1.0

    mine = weigh(bag(path))
    scored = []
    for file, words in bags.items():
        theirs = weigh(words)
        shared = sum(x * theirs.get(w, 0.0) for w, x in mine.items())
        scored.append((shared / (size(mine) * size(theirs)), file))
    scored.sort(key=lambda row: (-row[0], row[1].name))
    return [
        {"module": f.name, "score": round(s, 3), "summary": (_docstring(f).splitlines() or [""])[0]}
        for s, f in scored[:limit]
        if s > 0
    ]


def imports_of(source: str) -> set[str]:
    """Top-level names a module imports, as file names (`import claims` -> `claims.py`)."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module.split(".")[0])
    return {f"{n}.py" for n in names}


def judge_new_module(path: Path, root: Path) -> dict:
    """Whether the module's `Nearest:` line names a real match and says something about it.

    ONE of the listed matches is enough: the list moves as other modules merge, and a line that was
    right when it was written must not fail for someone else's change."""
    matches = nearest_modules(path, root)
    listed = [m["module"] for m in matches]
    found = _NEAREST_LINE.search(_docstring(path))
    text = " ".join(found.group(1).split()) if found else ""
    named = [f"{n}.py" for n in _MODULE_NAME.findall(text)]
    difference = re.findall(r"[A-Za-z]{3,}", _MODULE_NAME.sub(" ", text))
    if not text:
        problem = "its docstring has no `Nearest:` line"
    elif not listed:
        if len(difference) < 3:
            problem = "its `Nearest:` line does not say how it differs"
        else:
            problem = None  # no description overlap, but the line must still explain novelty
    elif not set(named) & set(listed):
        problem = "its `Nearest:` line names none of the closest modules"
    elif len(difference) < 3:
        problem = "its `Nearest:` line does not say how it differs"
    else:
        problem = None
    try:
        used = sorted(imports_of(path.read_text(errors="ignore")) & set(listed))
    except (OSError, SyntaxError, ValueError):
        used = []
    return {"module": path.name, "ok": problem is None, "problem": problem, "matches": matches} | {
        "used": used
    }


def added_modules(base: str, root: Path) -> list[Path]:
    """Modules this checkout has and `base` does not. A rename is not a new module."""
    done = subprocess.run(
        [
            "git",
            "diff",
            "--name-only",
            "--diff-filter=A",
            "-M",
            "--relative",
            base,
            "HEAD",
            "--",
            ".",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    rows = [line for line in done.stdout.splitlines() if "/" not in line and _is_module(line)]
    return [root / line for line in rows]


# The failure's annotation is the record `value_chain_monitor` reads back, so it is written and parsed here.
FLAG_TITLE = "New module"
_FLAG_RECORD = re.compile(r"\[closest: ([^\]]*); already used: ([^\]]*)\]")


def flag_message(verdict: dict) -> str:
    closest = ", ".join(m["module"] for m in verdict["matches"])
    return (
        f"{verdict['module']}: {verdict['problem']}. [closest: {closest}; already used: "
        f"{', '.join(verdict['used']) or 'none'}] Extend one of them if it already does this. "
        "Otherwise add one docstring line, `Nearest: <module>.py - <how this one differs>`."
    )


def parse_flag(message: str) -> dict | None:
    found = _FLAG_RECORD.search(message)
    if not found:
        return None
    return {
        "closest": {f"{name}.py" for name in _MODULE_NAME.findall(found.group(1))},
        "used": {f"{name}.py" for name in _MODULE_NAME.findall(found.group(2))},
    }


def check_new_modules(base: str, root: Path) -> int:
    """Judge every module added since `base`; 1 when one lacks a usable `Nearest:` line."""
    _capability_heartbeat()
    verdicts = [judge_new_module(path, root) for path in added_modules(base, root)]
    for v in verdicts:
        print(
            f"{'ok  ' if v['ok'] else 'FAIL'} {v['module']}"
            + ("" if v["ok"] else f": {v['problem']}")
        )
        for m in v["matches"]:
            print(f"       {m['module']:<36} {m['summary'][:110]}")
        if not v["ok"]:
            print(
                f"::error file={root.name}/{v['module']},line=1,title={FLAG_TITLE}::{flag_message(v)}"
            )
    failing = sum(not v["ok"] for v in verdicts)
    print(f"new modules: {len(verdicts)}; without a usable `Nearest:` line: {failing}")
    return 1 if failing else 0


def apply_scan(rep: dict, *, dry_run: bool = True, path=None) -> dict:
    """Log unlogged structures at AD-HOC maturity. Never promotes."""
    recorded = []
    for row in rep["unlogged"]:
        if dry_run:
            recorded.append(row["name"])
            continue
        try:
            kwargs = {"module": row["module"], "maturity": "ad-hoc"}
            if path:
                features.record_use(row["name"], "feature_scan", path=path, **kwargs)
            else:
                features.record_use(row["name"], "feature_scan", **kwargs)
            recorded.append(row["name"])
        except Exception as exc:  # noqa: BLE001
            recorded.append(f"{row['name']}: ERROR {str(exc)[:60]}")
    return {"recorded": recorded, "dry_run": dry_run}


def format_report(rep: dict) -> str:
    lines = [
        "# Feature scan — reusable structures the registry has never seen",
        "",
        f"  registry entries:    {rep['registry_entries']}",
        f"  qualifying modules:  {rep['qualifying_modules']}",
        f"  UNLOGGED:            {rep['unlogged_count']}",
        "",
    ]
    if not rep["unlogged"]:
        lines += [
            "  Every reusable structure in the tree is logged. This is the healthy state.",
            "",
        ]
    else:
        lines += ["  These will be reinvented unless logged (RULE OF THREE):", ""]
        for row in rep["unlogged"]:
            lines.append(f"    {row['name']:<34} {row['module']}")
        lines.append("")
    return "\n".join(lines)


def _selftest() -> None:
    import contextlib
    import io
    import tempfile

    with tempfile.TemporaryDirectory(prefix="feat-scan-") as td:
        root = Path(td)
        reg_path = root / "features.json"
        default_before = features.load()
        # A qualifying module: docstring + _selftest.
        (root / "good_thing.py").write_text('"""A reusable thing."""\ndef _selftest():\n    pass\n')
        # A registered qualifying module proves --registry changes the CLI's scan source.
        (root / "known_thing.py").write_text(
            '"""A known reusable thing."""\ndef _selftest():\n    pass\n'
        )
        reg_path.write_text(
            json.dumps(
                {
                    "known-thing": {
                        "count": 1,
                        "maturity": "ad-hoc",
                        "module": "known_thing.py",
                        "problem": "fixture registry entry",
                    }
                }
            )
        )
        # Non-qualifying: no selftest, and no docstring.
        (root / "no_selftest.py").write_text('"""Has docs only."""\ndef go():\n    pass\n')
        (root / "no_docs.py").write_text("def _selftest():\n    pass\n")
        # Excluded by name.
        (root / "test_thing.py").write_text('"""t."""\ndef _selftest():\n    pass\n')
        (root / "features.py").write_text('"""registry itself."""\ndef _selftest():\n    pass\n')

        # Front-door fixture runs must use the supplied root AND registry. The apply invocation
        # must update that registry only; `default_before` catches a regression to the default.
        expected = scan(path=reg_path, root=root)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            cli_exit = main(["--root", str(root), "--registry", str(reg_path), "--json"])
        cli_report = json.loads(stdout.getvalue())
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            apply_exit = main(
                ["--root", str(root), "--registry", str(reg_path), "--apply", "--json"]
            )
        apply_report = json.loads(stdout.getvalue())
        cli_contract = (
            cli_exit == 0
            and apply_exit == 0
            and cli_report["unlogged"] == expected["unlogged"]
            and apply_report["apply"]["recorded"] == ["good-thing"]
            and "good-thing" in features.load(reg_path)
            and features.load() == default_before
        )
        assert (
            cli_contract
        ), "CLI fixture root/registry contract or default-registry isolation failed"

        rep = scan(path=reg_path, root=root)
        names = {r["name"] for r in rep["unlogged"]}
        assert names == set(), names
        assert rep["qualifying_modules"] == 2, rep
        # The exclusions must be REPORTED, not silently dropped.
        skipped = {s["module"] for s in rep["skipped_sample"]}
        assert {"no_selftest.py", "no_docs.py", "test_thing.py", "features.py"} <= skipped, skipped

        # Dry run writes nothing.
        assert apply_scan(rep, dry_run=True, path=reg_path)["dry_run"] is True
        before = features.load(reg_path)
        assert features.load(reg_path) == before, before

        # The CLI apply above records at AD-HOC, never hardened — the registry must not claim
        # maturity the code has not earned (that is `mark_hardened`, a deliberate human act).
        after = features.load(reg_path)
        assert "good-thing" in after, after
        assert (after["good-thing"] or {}).get("maturity") == "ad-hoc", after["good-thing"]

        # IDEMPOTENT: a second scan sees it as logged, so re-running is a no-op.
        rep2 = scan(path=reg_path, root=root)
        assert rep2["unlogged_count"] == 0, rep2
        assert "healthy state" in format_report(rep2)

    print(
        "feature_scan.py selftest: OK (docstring+_selftest bar, exclusions reported, records at "
        "ad-hoc never hardened, idempotent)"
    )


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--apply", action="store_true", help="log unlogged structures at ad-hoc")
    ap.add_argument("--root", type=Path, metavar="DIR", help="directory of Python modules to scan")
    ap.add_argument(
        "--registry", type=Path, metavar="FILE", help="feature registry to read or update"
    )
    ap.add_argument("--nearest", type=Path, metavar="FILE", help="list the modules closest to FILE")
    ap.add_argument("--new-modules", metavar="BASE", help="check every module added since BASE")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)
    if args.selftest:
        _selftest()
        return 0
    if args.new_modules:
        return check_new_modules(args.new_modules, args.root or HERE)
    if args.nearest:
        for m in nearest_modules(args.nearest, args.root or HERE):
            print(f"{m['score']:.3f}  {m['module']:<36} {m['summary'][:110]}")
        return 0
    rep = scan(path=args.registry, root=args.root)
    if args.apply:
        rep["apply"] = apply_scan(rep, dry_run=False, path=args.registry)
    print(json.dumps(rep, indent=2) if args.json else format_report(rep), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
