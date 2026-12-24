"""Every src module is imported or named by production code, another test, or its docstring CLI."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import paths

REPO_ROOT = paths.checkout_root(paths.MODULE_DIR)
SRC_DIR = paths.MODULE_DIR
ORCHESTRATE_SH = REPO_ROOT / "orchestrate.sh"

CALLER_TREES = (
    SRC_DIR,
    REPO_ROOT / "scripts",
    REPO_ROOT / "config",
    REPO_ROOT / ".github",
)
OTHER_TEST_GLOB = "tests/test_*.py"


def _module_stem(path: Path) -> str:
    return path.stem


def _dedicated_test(stem: str) -> Path:
    return REPO_ROOT / "tests" / f"test_{stem}.py"


def _stated_command(docstring: str | None, stem: str) -> bool:
    if not docstring:
        return False
    return bool(re.search(rf"python3?\s+(?:src/)?{re.escape(stem)}\.py", docstring))


def _references_module(text: str, stem: str) -> bool:
    if f"{stem}.py" in text:
        return True
    if re.search(rf"\bimport\s+{re.escape(stem)}\b", text):
        return True
    if re.search(rf"\bfrom\s+{re.escape(stem)}\b", text):
        return True
    if re.search(rf"\b{re.escape(stem)}\.", text):
        return True
    return False


def _iter_caller_files(stem: str) -> list[Path]:
    files: list[Path] = []
    for tree in CALLER_TREES:
        if not tree.exists():
            continue
        if tree.is_file():
            files.append(tree)
            continue
        files.extend(p for p in tree.rglob("*") if p.is_file() and not p.name.endswith(".pyc"))
    if ORCHESTRATE_SH.is_file():
        files.append(ORCHESTRATE_SH)
    tests_dir = REPO_ROOT / "tests"
    dedicated = _dedicated_test(stem)
    if tests_dir.is_dir():
        files.extend(
            p
            for p in tests_dir.glob("test_*.py")
            if p.is_file() and p.resolve() != dedicated.resolve()
        )
    seen: set[Path] = set()
    ordered: list[Path] = []
    for path in files:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        ordered.append(path)
    return ordered


def _module_docstring(module_path: Path) -> str | None:
    text = module_path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    return ast.get_docstring(tree)


def unreferenced_src_modules() -> list[str]:
    """Module stems under src/ with no external reference and no stated CLI in the docstring."""
    offenders: list[str] = []
    for module_path in sorted(SRC_DIR.glob("*.py")):
        if module_path.name == "paths.py":
            continue
        stem = _module_stem(module_path)
        if _stated_command(_module_docstring(module_path), stem):
            continue
        found = False
        for caller in _iter_caller_files(stem):
            if caller.resolve() == module_path.resolve():
                continue
            try:
                text = caller.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if _references_module(text, stem):
                found = True
                break
        if not found:
            offenders.append(stem)
    return offenders


def test_every_src_module_has_a_caller_or_a_stated_command():
    missing = unreferenced_src_modules()
    assert not missing, (
        "src modules with no production/test caller and no `python3 src/<module>.py` in the "
        f"module docstring: {', '.join(missing)}"
    )
