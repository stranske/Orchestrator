"""Verify documented `capabilities.py` CLI commands parse with the real parser."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import capabilities
import paths

README = paths.REPO_ROOT / "README.md"
PROCEDURE = paths.REPO_ROOT / "docs" / "CAPABILITY_IMPROVE_PROCEDURE.md"
DOCUMENTED_FILES = (README, PROCEDURE)
SHELL_OPERATORS = frozenset({"|", "||", "&&", ";", "&"})


def _extract_code_snippets(markdown: str) -> list[str]:
    """Return fenced code lines and inline code spans from a Markdown document."""
    snippets: list[str] = []
    fenced = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
    for match in fenced.finditer(markdown):
        for line in match.group(1).splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                snippets.append(stripped)
    without_fences = fenced.sub("", markdown)
    for match in re.finditer(r"`([^`\n]+)`", without_fences):
        snippets.append(match.group(1).strip())
    return snippets


def _extract_capabilities_commands(path: Path) -> list[tuple[str, list[str]]]:
    """Extract every documented `capabilities.py` command as `(raw_snippet, argv)` pairs."""
    commands: list[tuple[str, list[str]]] = []
    for snippet in _extract_code_snippets(path.read_text(encoding="utf-8")):
        if "capabilities.py" not in snippet:
            continue
        # Split only on shell pipeline/list operators so angle-bracket placeholders like `<id>`
        # stay intact as argument values instead of being tokenized as shell redirections.
        lexer = shlex.shlex(snippet, posix=True, punctuation_chars="|;&")
        lexer.whitespace_split = True
        tokens = list(lexer)
        for idx, token in enumerate(tokens):
            if token != "capabilities.py" and not token.endswith("/capabilities.py"):
                continue
            argv: list[str] = []
            for follow in tokens[idx + 1 :]:
                if follow in SHELL_OPERATORS or follow.startswith(("2>", "1>")):
                    break
                argv.append(follow)
            if not argv:
                # Bare filename reference in prose (e.g. `` `capabilities.py` ``), not a command.
                continue
            commands.append((snippet, argv))
    return commands


def test_documented_capabilities_commands_parse() -> None:
    parser = capabilities.build_parser()
    seen_by_file: dict[Path, list[str]] = {}

    for doc_path in DOCUMENTED_FILES:
        extracted = _extract_capabilities_commands(doc_path)
        assert extracted, f"no capabilities.py commands extracted from {doc_path}"
        subcommands: list[str] = []
        for raw, argv in extracted:
            try:
                args = parser.parse_args(argv)
            except SystemExit as exc:
                raise AssertionError(
                    f"capabilities.py parser rejected command in {doc_path.name}: "
                    f"{raw!r} (argv={argv!r}, exit={exc.code})"
                ) from exc
            assert (
                args.command is not None
            ), f"capabilities.py command in {doc_path.name} parsed without a subcommand: {raw!r}"
            if args.command == "renew":
                try:
                    decoded = json.loads(args.condition)
                except ValueError as exc:
                    raise AssertionError(
                        f"renew --condition in {doc_path.name} is not valid JSON: {raw!r}"
                    ) from exc
                capabilities.validate_condition(decoded)
            subcommands.append(args.command)
        seen_by_file[doc_path] = subcommands

    assert "renew" in seen_by_file[README], seen_by_file[README]
    assert "summary" in seen_by_file[PROCEDURE], seen_by_file[PROCEDURE]
    assert "transition" in seen_by_file[PROCEDURE], seen_by_file[PROCEDURE]


def test_procedure_single_row_command_prints_one_ledger_row(tmp_path: Path) -> None:
    """The documented ledger-row reader in CAPABILITY_IMPROVE_PROCEDURE.md runs and prints one row."""
    candidates = [
        raw
        for raw, argv in _extract_capabilities_commands(PROCEDURE)
        if argv == ["summary"] and "|" in raw and "<id>" in raw
    ]
    assert len(candidates) == 1, f"expected one single-row summary pipeline, got {candidates!r}"
    cap_id = next(iter(capabilities.KNOWN_GATES))
    script = paths.MODULE_DIR / "capabilities.py"
    command = (
        candidates[0]
        .replace(
            "python3 capabilities.py",
            f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}",
            1,
        )
        .replace("python3 -c", f"{shlex.quote(sys.executable)} -c", 1)
        .replace("<id>", shlex.quote(cap_id))
    )
    env = {
        **os.environ,
        "ORCH_STATE_DIR": str(tmp_path / "state"),
        "ORCH_LOCAL_RUNTIME": str(tmp_path / "runtime"),
    }
    env.pop("ORCH_CAPABILITIES_PATH", None)
    done = subprocess.run(command, shell=True, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    row = json.loads(done.stdout)
    assert isinstance(row, dict) and row.get("capability_id") == cap_id, row
