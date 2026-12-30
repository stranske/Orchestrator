"""Suite-wide guard: no test may read a file under tests/ that the exec mirror will not have.

THE INCIDENT (2026-10-02). PR #349 added `tests/fixtures/ux_review_adversarial_2026_09_22.txt` and a
test that read it. The file was tracked, so the test passed in every checkout and in CI, and it
was the one failure of the exec mirror's `verify.py` (`FileNotFoundError`): `orch-sync-mirror.sh`
shipped `tests/*.py` and `tests/rail_exercises` and nothing else under `tests/`. #365 inlined that
capture.
The sync now ships the whole tree as `git archive HEAD tests`, so every file git puts in that
archive travels without anyone naming it.

That leaves one way for a test's input to be missing from the mirror: git leaves it out of the
archive. There are three cases, and CI sees none of them when the test skips on a bare runner (no
agent CLIs, no ledger; see `env_prereq`), while the mirror has every local prerequisite and runs it:

* **untracked**: written beside the test and never `git add`ed;
* **ignored**: swallowed by a `.gitignore` pattern (`data/`, `*.db`, `*.lock` and others match
  under `tests/` too), so `git add tests/` skips it without a word;
* **export-ignore**: tracked, but a `.gitattributes` rule keeps it out of every `git archive`. That
  file is synced into this repo from Workflows, so the rule can arrive without anyone here
  deciding it.

Once per session this guard asks git for that set and fails any test that READS a file in it. A
test that would have passed here and failed in the mirror after merge now fails here first, and the
failure names the file and the fix.

Design notes:

* **It watches reads as they happen; it does not grep test sources.** A test's inputs are known for
  certain only when they are opened, and the `sys.addaudithook` "open" event fires once for every
  read path the suite uses: `open`, `Path.read_text`/`read_bytes`, `os.open`, `io.open_code`,
  `shutil.copy`/`copytree` (measured on 3.12).
* **Only reads count, and only of files present when the session started.** A truncating write
  takes the file out of the set, because what the test reads back afterwards is its own output.
* **`.py` is out of scope.** Imports raise the same event for every module and its `.pyc`, and the
  collection floor already catches a test module CI cannot see, since `collected` is an EQUALITY.
* **OS and Dropbox junk is out of scope.** `.DS_Store` and "... conflicted copy ..." files are never
  a test's input, and the owner's Dropbox checkout holds about twenty under `tests/`. One sits in
  the contract directory that `tests/test_model_profile_trial.py` copies, so watching them would
  turn that checkout red over files `git archive` already leaves out.
* **The verdict is a failed REPORT, not an exception from `open()`.** The code under test could
  swallow an exception, but it cannot un-fail a report, and `verify.py` reads the counts.
* **With nothing to watch, it installs no hook.** In CI and in a clean worktree the set is empty,
  so the suite pays nothing there.
* **It is disarmed where git cannot answer, and that loses nothing.** The exec mirror is a file
  copy whose `tests/` IS the archive, so every file in it was tracked at the synced commit.
  `test_tracked_test_inputs.py` asserts the guard is armed exactly when git can answer, which makes
  a guard that silently stopped arming in a checkout a red rather than a quiet pass.
"""

from __future__ import annotations

import atexit
import errno
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------------------------
# THE CAPABILITY LEDGER IS NEVER A TEST'S (2026-12-08).
#
# THE INCIDENT (2026-12-07). `tests/test_triage_shadow.py::test_switch_review_main_text_out_...`
# drives `switch_review.main()` with only the Brain isolated. `capabilities.REG` still resolved to
# the machine's live ledger (`$ORCH_LOCAL_RUNTIME/capabilities.json`), and a local run wrote 16
# renewal-condition events into it (stranske/Orchestrator#1610 fixed that writer and removed them).
# Nothing in the suite isolated the ledger: each test that thought of it patched `REG` itself, and
# a test that reached the live weekly path without thinking of it wrote the owner's ledger. CI never
# saw it, because a runner has no ledger.
#
# TWO LAYERS, both installed before any test module imports `capabilities`:
# * **Redirect.** `ORCH_CAPABILITIES_PATH` points at a private COPY of the ledger the session would
#   have used, so a test that reads live rows still reads them, its writes land in the copy, and a
#   child process inherits the copy. Where there is no ledger (CI), the copy is a path nobody has
#   created, exactly as before.
# * **Guard.** An audit hook REFUSES any write to the real ledger, or to the machine's default one
#   (an `open` for writing, an `os.replace`/`os.rename`/`os.remove` onto it), from a test that
#   unsets the variable and re-resolves the path or from code that builds the path itself. The
#   refusal is a PermissionError, so nothing reaches the file, and the test's report is failed as
#   well, like the tracked-inputs guard below, so swallowing the error does not hide it. The
#   terminal summary prints the count, 0 included. Reads stay allowed.
# `tests/test_capability_ledger_isolation.py` pins both, and that the real path is the one
# `capabilities` itself resolves.
# ---------------------------------------------------------------------------------------------
LEDGER_ENV = "ORCH_CAPABILITIES_PATH"
# switch_review's weekly admission section runs capability_admission.report over the whole ledger
# (~20 s); the many tests that drive switch_review.main() skip it. Its own tests set it back to 1.
os.environ.setdefault("ORCH_SWITCH_REVIEW_ADMISSION", "0")
# #2177 / #2309: no test sees this machine's stored experiments, and one private folder per process.
# Like `_COPY_OWNER_ENV` below, this file can execute twice in one process (e.g.
# tests/test_tracked_test_inputs.py loads it under another name during collection). A second
# execution in the same process must reuse this process's folder instead of creating another and
# overwriting ORCH_EXP_DIR after `exp_abcd` already bound `exp_abcd.EXP_DIR` at import time. A
# child process (an xdist worker, a child pytest) has another pid and still gets its own folder.
EXP_DIR_ENV = "ORCH_EXP_DIR"
_EXP_DIR_OWNER_ENV = "ORCH_TEST_EXP_DIR_PID"
if os.environ.get(_EXP_DIR_OWNER_ENV) == str(os.getpid()) and os.environ.get(EXP_DIR_ENV):
    _EXP_TEST_DIR = Path(os.environ[EXP_DIR_ENV])
else:
    _EXP_TEST_DIR = Path(tempfile.mkdtemp(prefix="orch-test-exp-"))
    os.environ[EXP_DIR_ENV] = str(_EXP_TEST_DIR)
    os.environ[_EXP_DIR_OWNER_ENV] = str(os.getpid())
    atexit.register(shutil.rmtree, _EXP_TEST_DIR, True)
# ledger_reconcile's owner-question settlement check runs two read-only models; unrelated tests
# that call reconcile() skip live model calls. Its own tests set it back to 1.
os.environ.setdefault("ORCH_OWNER_QUESTION_CHECK", "0")
# Set by the first session on this machine and inherited by every process it starts (xdist workers,
# a child pytest, a CLI under test), so none of them mistakes the private copy for the real ledger.
REAL_LEDGER_ENV = "ORCH_TEST_REAL_CAPABILITIES_PATH"


def resolve_ledger(environ) -> Path:
    """The ledger `capabilities.REG` resolves under `environ`: an explicit path wins (pinned by
    tests/test_capability_ledger_isolation.py against `capabilities` itself)."""
    runtime = environ.get("ORCH_LOCAL_RUNTIME", Path.home() / ".codex" / "orchestrator")
    return Path(environ.get(LEDGER_ENV, Path(runtime) / "capabilities.json"))


REAL_LEDGER = Path(os.environ.get(REAL_LEDGER_ENV) or resolve_ledger(os.environ))
os.environ[REAL_LEDGER_ENV] = str(REAL_LEDGER)
# Guarded: the session's real ledger, and the machine's default one, which a test reaches by
# unsetting the variables. Reads of either stay allowed; tests that check live rows read them.
_GUARDED = {REAL_LEDGER, resolve_ledger({})}
_REAL_KEYS = {key for p in _GUARDED for key in (os.path.abspath(p), os.path.realpath(p))}
# The variable may name any file, so the fast path matches the guarded ledgers' own file names.
_REAL_NAMES = tuple({os.path.basename(key) for key in _REAL_KEYS})
# ONE COPY PER PROCESS. This file can execute twice in one process:
# tests/test_tracked_test_inputs.py loads it again under another module name to test its guard.
# A second execution that made a second copy and re-pointed the variable left the session's own
# conftest naming a copy the variable no longer named, so every whole-suite run (where each xdist
# worker collects both modules) failed test_the_suite_runs_against_a_private_copy, and the main
# branch's reconcile-floor job, which needs a fully green whole-suite run, could not drain the
# floor (2026-12-09 to 2026-12-10). The process that made the copy is recorded beside it; a re-run
# in that process reuses it. A child process (an xdist worker, a child pytest) has another pid,
# so it still makes its own copy.
_COPY_OWNER_ENV = "ORCH_TEST_LEDGER_COPY_PID"
if os.environ.get(_COPY_OWNER_ENV) == str(os.getpid()) and os.environ.get(LEDGER_ENV):
    TEST_LEDGER = Path(os.environ[LEDGER_ENV])
    _LEDGER_COPY_DIR = TEST_LEDGER.parent
    # The first execution redirected before anything imported `capabilities`, or recorded that it
    # could not; ledger_isolated() still compares `capabilities.REG` with the copy either way.
    _IMPORTED_BEFORE_REDIRECT = False
else:
    _LEDGER_COPY_DIR = Path(tempfile.mkdtemp(prefix="orch-test-ledger-"))
    atexit.register(shutil.rmtree, _LEDGER_COPY_DIR, True)
    TEST_LEDGER = _LEDGER_COPY_DIR / "capabilities.json"
    if REAL_LEDGER.is_file():
        # Writers replace the ledger atomically, so one read is one whole version of it.
        shutil.copyfile(REAL_LEDGER, TEST_LEDGER)
    # Imported already (a plugin, or this file copied into a repo that loads it late): the module
    # kept the real path, so the summary says the suite is not isolated instead of pretending.
    _IMPORTED_BEFORE_REDIRECT = "capabilities" in sys.modules
    os.environ[LEDGER_ENV] = str(TEST_LEDGER)
    os.environ[_COPY_OWNER_ENV] = str(os.getpid())


def ledger_isolated() -> str | None:
    """None when the session runs against the copy; otherwise why not. Read when it is printed."""
    if _IMPORTED_BEFORE_REDIRECT:
        return "`capabilities` was imported before tests/conftest.py redirected it"
    if os.environ.get(LEDGER_ENV) != str(TEST_LEDGER):
        return f"${LEDGER_ENV} is {os.environ.get(LEDGER_ENV)!r}, not the private copy"
    loaded = sys.modules.get("capabilities")
    reg = getattr(loaded, "REG", None)
    if loaded is not None and reg is not None and Path(reg) != TEST_LEDGER:
        return f"capabilities.REG is {reg}, not the private copy"
    return None


LEDGER_WRITE_PROPERTY = "real_capability_ledger_write"
_LEDGER_HITS: list[str] = []
_LEDGER_WRITERS: list[str] = []
_LEDGER_EVENTS = frozenset({"open", "os.rename", "os.remove", "os.truncate", "os.link"})
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def _is_real_ledger(path) -> bool:
    if isinstance(path, int):
        return False
    text = os.fsdecode(path)
    if not text.endswith(_REAL_NAMES):  # the fast path: almost every audited open
        return False
    return os.path.abspath(text) in _REAL_KEYS or os.path.realpath(text) in _REAL_KEYS


def ledger_write(event: str, args: tuple) -> str | None:
    """What a write to the real ledger did, or None. Reads are allowed: only writes are a hit."""
    if event == "open":
        path, mode, flags = args[0], args[1], args[2]
        writes = bool(flags & _WRITE_FLAGS) if mode is None else any(c in mode for c in "wax+")
        return f"open({mode or flags!r})" if writes and _is_real_ledger(path) else None
    if event in ("os.rename", "os.link"):
        src, dst = args[0], args[1]
        if _is_real_ledger(dst):
            return f"{event} onto it"
        return f"{event} away from it" if _is_real_ledger(src) else None
    if event in ("os.remove", "os.truncate"):
        return event if _is_real_ledger(args[0]) else None
    return None


def _ledger_audit(event: str, args: tuple) -> None:
    if event not in _LEDGER_EVENTS:
        return
    try:
        what = ledger_write(event, args)
    except Exception:  # noqa: BLE001 -- an observer must never break the call it observes
        return
    if what is not None:
        # Recorded first, so the test fails even when the code under test swallows the refusal.
        _LEDGER_HITS.append(what)
        raise PermissionError(
            errno.EACCES, f"a test may not write the real capability ledger ({what})", str(args[0])
        )


sys.addaudithook(_ledger_audit)  # cannot be removed; it watches one path


def ledger_write_text(hits: list[str]) -> str:
    return (
        f"this test tried to write the REAL capability ledger {REAL_LEDGER} "
        f"({', '.join(sorted(set(hits)))}), and the write was refused. Tests run against a private copy, "
        f"${LEDGER_ENV}={TEST_LEDGER}; pass an explicit ledger path, or leave the variable set "
        "(tests/conftest.py, 'THE CAPABILITY LEDGER IS NEVER A TEST'S')."
    )


def _charge_ledger(report: pytest.TestReport | pytest.CollectReport) -> None:
    """Fail the report for the phase in which the real ledger was written."""
    if not _LEDGER_HITS:
        return
    text = ledger_write_text(list(_LEDGER_HITS))
    _LEDGER_HITS.clear()
    report.user_properties.append((LEDGER_WRITE_PROPERTY, text))
    if report.failed:
        report.sections.append(("real capability ledger", text))
    else:
        report.outcome = "failed"
        report.longrepr = text


def ledger_summary_line(writers: int, *, not_isolated: str | None = None) -> str:
    """One line, always printed, the drained state included. Words verify.py does not parse."""
    head = (
        f"capability ledger isolation: tests ran against a private copy ({TEST_LEDGER})"
        if not_isolated is None
        else f"capability ledger isolation: NOT ISOLATED, {not_isolated}"
    )
    return f"{head}; tests that tried to write the real ledger {REAL_LEDGER}: {writers}"


_SHELL_NAMES = {"sh", "bash", "zsh", "dash"}
# Shell invocation options that consume the next argv word as their value.
_SHELL_SHORT_VALUE_OPTIONS = {"o", "O"}
_SHELL_LONG_VALUE_OPTIONS = {"--rcfile", "--init-file"}
# Shell words that only dispatch the next word, so `exec gh ...` launches gh.
_LAUNCH_PREFIXES = {"exec", "command", "builtin"}
# `env` options that take the next word as their value (GNU and BSD).
_ENV_VALUE_OPTIONS = {"-u", "--unset", "-C", "--chdir", "-P"}


def _guard_note(what: str, exc: Exception, fallback: str) -> None:
    """Name a failed lookup in the test's captured stderr; the launch itself goes on."""
    print(
        f"real-gh guard: {what} failed ({type(exc).__name__}: {exc}); {fallback}", file=sys.stderr
    )


def _temp_roots(extra_roots=()) -> list[Path]:
    roots = []
    for candidate in (tempfile.gettempdir(), os.environ.get("TMPDIR"), *extra_roots):
        if candidate:
            try:
                roots.append(Path(candidate).resolve())
            except Exception as exc:  # noqa: BLE001 -- classification must never break a launch
                _guard_note(f"temporary root {candidate!r}", exc, "that root is left out")
    return roots


def _exe_is_real_gh(exe: str, *, path=None, cwd=None, extra_roots=()) -> bool:
    if os.path.basename(exe) != "gh":
        return False
    if exe == "gh" or os.path.basename(exe) == exe:
        # Resolve the way the child will: through the PATH it is handed, not
        # the test process's PATH. A test that puts a stub gh first on the
        # child's PATH (env=... or a monkeypatched PATH) launches that stub.
        found = shutil.which(exe, path=path)
        if not found:
            return False  # missing on the child's PATH → FileNotFoundError, not real gh
    else:
        found = exe
    try:
        resolved = Path(found)
        if not resolved.is_absolute():
            resolved = Path(cwd or os.getcwd()) / resolved
        resolved = resolved.resolve()
        if any(resolved.is_relative_to(root) for root in _temp_roots(extra_roots)):
            return False
    except Exception as exc:  # noqa: BLE001 -- an unresolvable path is not proven a stub
        _guard_note(f"path of {found!r}", exc, "treated as the real gh")
    return True


def _effective_path(env) -> str | None:
    if env is None:
        return None  # the child inherits this process's PATH; which() reads it
    try:
        if "PATH" in env:
            return os.fsdecode(env["PATH"])
    except Exception as exc:  # noqa: BLE001
        _guard_note("the child's PATH", exc, "the system default path is used")
    return os.defpath


def _segment_words(text: str) -> list[str]:
    """The words a shell command segment launches, past dispatch words."""
    tokens = text.split()
    while tokens and (tokens[0] in _LAUNCH_PREFIXES or _is_env_assignment(tokens[0])):
        tokens = tokens[1:]
    return tokens


def _is_env_assignment(token: str) -> bool:
    name, sep, _ = token.partition("=")
    return bool(sep) and name.replace("_", "").isalnum() and not name[0].isdigit()


def _past_env(argv: list[str], path, cwd) -> tuple[list[str], str | None, object]:
    """What `env [options] [NAME=value ...] command ...` launches, with the PATH and folder it gives it."""
    words = argv[1:]
    while words:
        word = words[0]
        name, sep, value = word.partition("=")
        if word in _ENV_VALUE_OPTIONS or word in {"-S", "--split-string"}:
            name, value, words = word, "".join(words[1:2]), words[2:]
        elif word.startswith("--") and sep:
            words = words[1:]
        elif word.startswith("-S"):
            name, value, words = "-S", word[2:], words[1:]
        elif word.startswith("-"):
            words = words[1:]
            continue
        elif _is_env_assignment(word):
            words = words[1:]
            if name == "PATH":
                path = value
            continue
        else:
            break
        if name in {"-S", "--split-string"}:
            words = [*shlex.split(value), *words]
        elif name in {"-C", "--chdir"}:
            cwd = os.path.join(cwd or os.getcwd(), value)
        elif name == "-P":
            path = value
    return words, path, cwd


def _shell_c_script(argv: list[str]) -> str | None:
    """Return the command string of a shell `-c` invocation, or None if `-c` is not set."""
    words = argv[1:]
    seen_c = False
    i = 0
    while i < len(words):
        word = words[i]
        if word in {"--", "-", "+"}:
            i += 1
            break
        if word.startswith("--"):
            i += 2 if word in _SHELL_LONG_VALUE_OPTIONS else 1
            continue
        if len(word) > 1 and word[0] in {"-", "+"}:
            flags = word[1:]
            if "c" in flags:
                seen_c = True
            i += 1 + sum(flag in _SHELL_SHORT_VALUE_OPTIONS for flag in flags)
            continue
        break
    return words[i] if seen_c and i < len(words) else None


def _is_real_gh_words(argv: list[str], *, path, cwd, extra_roots) -> bool:
    if argv and os.path.basename(argv[0]) == "env":
        argv, path, cwd = _past_env(argv, path, cwd)
    if not argv:
        return False
    if os.path.basename(argv[0]) in _SHELL_NAMES:
        script = _shell_c_script(argv)
        if script is not None:
            return _is_real_gh_text(script, path=path, cwd=cwd, extra_roots=extra_roots)
    return _exe_is_real_gh(argv[0], path=path, cwd=cwd, extra_roots=extra_roots)


def _is_real_gh_text(text: str, *, path, cwd, extra_roots) -> bool:
    # First token of each command segment (`a && gh ...`, `x; gh ...`) is a launch.
    segments = (
        text.replace("&&", ";").replace("||", ";").replace("|", ";").replace("\n", ";")
    ).split(";")
    return any(
        _is_real_gh_words(_segment_words(s), path=path, cwd=cwd, extra_roots=extra_roots)
        for s in segments
    )


def _is_real_gh_call(argv, executable=None, *, env=None, cwd=None, extra_roots=()) -> bool:
    path = _effective_path(env)
    where = {"path": path, "cwd": cwd, "extra_roots": extra_roots}
    try:
        if executable is not None:
            return _exe_is_real_gh(os.fsdecode(executable), **where)
        if isinstance(argv, (str, bytes)):
            return _is_real_gh_text(os.fsdecode(argv).strip(), **where)
        return _is_real_gh_words([os.fsdecode(word) for word in argv or ()], **where)
    except Exception as exc:  # noqa: BLE001 -- the launch itself reports a malformed command
        _guard_note(f"command {argv!r}", exc, "not treated as the real gh")
        return False


_REAL_GH_MSG = (
    "test called the real `gh` program; inject a fake reader (gh_fn=...) "
    "or mark the test @pytest.mark.allows_real_gh (tests/conftest.py, #2177)"
)


@pytest.fixture(autouse=True)
def _block_real_gh(request, monkeypatch):
    if request.node.get_closest_marker("allows_real_gh") is not None:
        return
    real_run, real_popen = subprocess.run, subprocess.Popen
    real_call, real_check_call = subprocess.call, subprocess.check_call
    real_check_output, real_system = subprocess.check_output, os.system

    def _cmd(a, k):
        return a[0] if a else k.get("args", k.get("command"))

    # A stub gh a test installs under its own pytest temp root is not the real
    # program, even where CI's runner-owned basetemp is outside $TMPDIR.
    extra_roots = ()
    try:
        extra_roots = (request.config._tmp_path_factory.getbasetemp(),)
    except Exception as exc:  # noqa: BLE001 -- classification falls back to $TMPDIR alone
        _guard_note("pytest's temporary root", exc, "only $TMPDIR counts as temporary")

    def _blocked(a, k) -> bool:
        return _is_real_gh_call(
            _cmd(a, k),
            executable=k.get("executable"),
            env=k.get("env"),
            cwd=k.get("cwd"),
            extra_roots=extra_roots,
        )

    def guarded_run(*a, **k):
        if _blocked(a, k):
            raise AssertionError(_REAL_GH_MSG)
        return real_run(*a, **k)

    def guarded_popen(*a, **k):
        if _blocked(a, k):
            raise AssertionError(_REAL_GH_MSG)
        return real_popen(*a, **k)

    def guarded_call(*a, **k):
        if _blocked(a, k):
            raise AssertionError(_REAL_GH_MSG)
        return real_call(*a, **k)

    def guarded_check_call(*a, **k):
        if _blocked(a, k):
            raise AssertionError(_REAL_GH_MSG)
        return real_check_call(*a, **k)

    def guarded_check_output(*a, **k):
        if _blocked(a, k):
            raise AssertionError(_REAL_GH_MSG)
        return real_check_output(*a, **k)

    def guarded_system(command, *a, **k):
        if _is_real_gh_call(command, extra_roots=extra_roots):
            raise AssertionError(_REAL_GH_MSG)
        return real_system(command, *a, **k)

    monkeypatch.setattr(subprocess, "run", guarded_run)
    monkeypatch.setattr(subprocess, "Popen", guarded_popen)
    monkeypatch.setattr(subprocess, "call", guarded_call)
    monkeypatch.setattr(subprocess, "check_call", guarded_check_call)
    monkeypatch.setattr(subprocess, "check_output", guarded_check_output)
    monkeypatch.setattr(os, "system", guarded_system)


@pytest.fixture(autouse=True)
def _no_live_machine_readings(monkeypatch):
    """router.local_capacity reads this machine's memory, disk and GitHub ledger; a test states its own."""
    try:
        import router
    except ModuleNotFoundError:
        return  # standalone guard-test repos copy this conftest without src/
    monkeypatch.setattr(router, "LOCAL_CHECKS", ())


@pytest.fixture(autouse=True)
def isolate_agy_quota_poll(tmp_path, monkeypatch):
    try:
        import agy_fallback
    except ModuleNotFoundError as exc:
        if exc.name != "agy_fallback":
            raise
        return

    monkeypatch.setattr(agy_fallback, "POLL", tmp_path / "agy-usage.json")


@pytest.fixture(autouse=True)
def isolate_agy_stores(tmp_path, monkeypatch):
    """The host's live Antigravity conversation stores never reach a test.

    `value_chain_monitor.agy_confinement` and `adapters` read `ORCH_GEMINI_DIR` (falling back
    to `adapters.AGENT_RUNTIME / 'gemini' / '.gemini'`) and `adapters.AGY_HOME`. On a developer
    machine those stores hold thousands of transcripts (~0.80 GB) that CI does not have.
    Pointing `_AGY_ISOLATED_ROOT` and `adapters.AGY_HOME` at empty temporary directories keeps
    tests isolated without exporting `ORCH_GEMINI_DIR` into subprocess dispatch tests; tests
    that exercise the stores override `ORCH_GEMINI_DIR` and `adapters.AGY_HOME` explicitly.
    """
    monkeypatch.delenv("ORCH_GEMINI_DIR", raising=False)
    monkeypatch.delenv("ORCH_AGY_HOME", raising=False)
    try:
        import adapters
        import value_chain_monitor
    except ModuleNotFoundError:
        return  # standalone guard-test repos copy this conftest without src/
    monkeypatch.setattr(adapters, "AGY_HOME", tmp_path / "agy-home" / "antigravity-cli")
    monkeypatch.setattr(
        value_chain_monitor,
        "_AGY_ISOLATED_ROOT",
        tmp_path / "agy-isolated" / ".gemini",
    )


TESTS_DIR = Path(__file__).parent


@pytest.fixture(autouse=True)
def isolate_capacity_shed_markers(tmp_path, monkeypatch):
    """The host's live shed markers never reach a test.

    `adapters.tier_ceiling` reads them on every dispatch path, so an active tier-scoped gemini
    marker on the developer's machine would turn every `full` resolution in the suite into Flash.
    """
    try:
        import capacity
    except ModuleNotFoundError:
        return  # standalone guard-test repos copy this conftest without src/
    monkeypatch.setattr(capacity, "SHED_DIR", tmp_path / "capacity-shed-isolated")


@pytest.fixture(autouse=True)
def isolate_model_refusals(tmp_path, monkeypatch):
    """The host's live model refusals never reach a test: `adapters.automatic_profile_within_cap`
    reads them on every automatic selection, so a refused codex model on the developer's machine
    would drop that profile from every routing test."""
    try:
        import rate_incidents
    except ModuleNotFoundError:
        return  # standalone guard-test repos copy this conftest without src/
    monkeypatch.setattr(rate_incidents, "MODEL_REFUSAL_DIR", tmp_path / "model-refusals")


@pytest.fixture(autouse=True)
def isolate_incident_lock(tmp_path, monkeypatch):
    """Every test takes its own incident/shed lock, never the host's.

    `rate_incidents.LOCK_FILE` lives in the handoff folder, which every xdist worker and the live
    lanes share. `capacity._shed` takes that lock without blocking and reads a refusal as "still
    shed", so a test that met another worker's hold failed: test_pacing's quota-release cases did
    on stranske/Orchestrator#1874 (run 49937465897), and holding the lock from a second process
    reproduces it every time."""
    try:
        import rate_incidents
    except ModuleNotFoundError:
        return  # standalone guard-test repos copy this conftest without src/
    monkeypatch.setattr(rate_incidents, "LOCK_FILE", tmp_path / "rate-limit-incidents.ndjson.lock")


@pytest.fixture(autouse=True)
def default_model_refusal_probe_off(monkeypatch):
    """capacity.py's model-refusal probe sends a real model request; tests opt in explicitly."""
    monkeypatch.setenv("ORCH_MODEL_REFUSAL_PROBE", "0")


@pytest.fixture(autouse=True)
def default_launch_check_off(monkeypatch):
    """The local launch-binary check reads this machine's filesystem; tests opt in explicitly."""
    monkeypatch.setenv("ORCH_LAUNCH_CHECK", "0")


@pytest.fixture(autouse=True)
def default_billing_probe_off(monkeypatch):
    """capacity.py's billing-hold probe sends a real model request; tests opt in explicitly."""
    monkeypatch.setenv("ORCH_BILLING_PROBE", "0")


@pytest.fixture(autouse=True)
def default_unowned_pr_scan_off(monkeypatch):
    """The weekly unowned-PR scan reads this machine's lane journals and live GitHub; tests that
    exercise it call `switch_review.unowned_open_prs` with injected journals and a fake gh."""
    monkeypatch.setenv("ORCH_UNOWNED_PR_SCAN", "0")


@pytest.fixture(autouse=True)
def default_lane_hooks_review_off(monkeypatch):
    """The weekly lane-hooks review writes lane-hooks.json under the state dir; tests that exercise
    it call `lane_hooks.review` with an explicit path."""
    monkeypatch.setenv("ORCH_LANE_HOOKS_REVIEW", "0")


@pytest.fixture(autouse=True)
def default_capability_improvement_off(monkeypatch):
    """The weekly capability-improvement check reads the Brain's owner-question history; tests
    that exercise it call `capability_improvement.section` with injected history and recorder."""
    monkeypatch.setenv("ORCH_CAPABILITY_IMPROVE", "0")


@pytest.fixture(autouse=True)
def isolate_provision_events(tmp_path, monkeypatch):
    """Provision tests and their subprocesses must never append to the production ledger."""
    path = tmp_path / "provision-events.ndjson"
    monkeypatch.setenv("ORCH_PROVISION_EVENTS_PATH", str(path))
    monkeypatch.setenv("LANE_API_EVENTS", str(tmp_path / "github-api-events.jsonl"))
    # This conftest is also copied into standalone guard-test repos with no src/.
    # Patch an already imported module; later imports read the temporary env path.
    loaded = sys.modules.get("provision")
    if loaded is not None:
        monkeypatch.setattr(loaded, "PROVISION_EVENTS_PATH", path)


@pytest.fixture(autouse=True)
def isolate_mined_playbook_rules(tmp_path, monkeypatch):
    """repo_knowledge.context_for renders playbook_miner's admitted rules from the machine's
    candidate file (2026-12-12). A test must never see this machine's mined rules: point the gate
    at an absent file, and its tombstones and read state at temporary ones."""
    absent = tmp_path / "playbook-miner-candidates.absent.json"
    monkeypatch.setenv("PLAYBOOK_MINER_ADMIT_FROM", str(absent))
    loaded = sys.modules.get("playbook_miner")
    if loaded is not None:
        monkeypatch.setattr(loaded, "ADMIT_FROM", str(absent))
        monkeypatch.setattr(loaded, "TOMBSTONES_PATH", tmp_path / "pbm-tombstones.json")
        monkeypatch.setattr(loaded, "READ_STATE_PATH", tmp_path / "pbm-p1-read.json")
        monkeypatch.setattr(loaded, "PUSH_OUTCOMES_PATH", tmp_path / "pbm-p1-pushes.json")


WHY = {
    "untracked": "not tracked by git: `git add` it",
    "ignored": (
        "matched by .gitignore, so `git add tests/` skips it: narrow the pattern or `git add -f` it"
    ),
    "export-ignore": (
        "tracked, but .gitattributes marks it export-ignore, so `git archive` leaves it out"
    ),
}


@dataclass
class Guard:
    armed: bool
    detail: str
    # Every absolute spelling of a watched path -> (its path under tests/, why it would not ship).
    watched: dict[str, tuple[str, str]] = field(default_factory=dict)


def is_junk(name: str) -> bool:
    """Files the OS and Dropbox create beside real ones. Never a test's input, never shipped."""
    return name == ".DS_Store" or " conflicted copy" in name


def in_scope(rel: str) -> bool:
    name = os.path.basename(rel)
    return not name.endswith((".py", ".pyc")) and not is_junk(name)


def effect(mode: str | None, flags: int) -> str:
    """'read', 'truncate' or 'other', from an audit "open" event's mode and flags.

    Python reports the mode without its 'b' ('r', 'r+', 'w', 'a', ...), and None for `os.open`,
    whose intent is carried by the flags alone.
    """
    if mode is None:
        if flags & os.O_TRUNC:
            return "truncate"
        return "other" if (flags & os.O_ACCMODE) == os.O_WRONLY else "read"
    if "w" in mode:
        return "truncate"
    if "r" in mode or "+" in mode:
        return "read"
    return "other"


def _split(out: bytes) -> list[str]:
    return [os.fsdecode(p) for p in out.split(b"\0") if p]


def arm(tests_dir: Path) -> Guard:
    """Ask git which files under `tests_dir` `git archive HEAD` would leave out of the mirror."""
    if shutil.which("git") is None:
        return Guard(False, "git is not on PATH, so nothing can say which files are tracked")

    def git(*args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["git", "-C", str(tests_dir), *args],
            input=stdin,
            capture_output=True,
            timeout=60,
            check=False,
        )

    def failed(proc: subprocess.CompletedProcess[bytes]) -> Guard:
        cmd = " ".join(str(a) for a in proc.args[3:5])
        return Guard(False, f"`{cmd}` failed in {tests_dir}: {os.fsdecode(proc.stderr).strip()}")

    found: dict[str, str] = {}
    try:
        top = git("rev-parse", "--show-toplevel")
        if top.returncode != 0:
            return Guard(
                False,
                f"{tests_dir.parent} is not a git checkout. In the exec mirror that loses nothing: "
                f"its tests/ IS `git archive HEAD tests`, so every file in it was tracked",
            )
        root = Path(os.fsdecode(top.stdout.strip()))
        if root.resolve() != tests_dir.parent.resolve():
            return Guard(
                False,
                f"{tests_dir} sits inside a repository rooted at {root}, not at its own checkout, "
                f"so that repository's index says nothing about what this tree ships",
            )
        for why, args in (
            ("untracked", ("--others", "--exclude-standard")),
            ("ignored", ("--others", "--ignored", "--exclude-standard")),
        ):
            proc = git("ls-files", "-z", *args, "--", ".")
            if proc.returncode != 0:
                return failed(proc)
            found.update((rel, why) for rel in _split(proc.stdout) if in_scope(rel))
        proc = git("ls-files", "-z", "--", ".")
        if proc.returncode != 0:
            return failed(proc)
        tracked = [rel for rel in _split(proc.stdout) if in_scope(rel)]
        if tracked:
            # Only a file HEAD already holds can be export-ignored. One staged for the next commit
            # is missing from the archive because it is not in HEAD yet, and it ships with the
            # change that reads it; counting it here labelled a freshly `git add`ed fixture
            # "export-ignore" in a repository with no .gitattributes at all (2026-10-02).
            proc = git("ls-tree", "-r", "-z", "--name-only", "HEAD", "--", ".")
            if proc.returncode != 0:
                return failed(proc)
            in_head = set(_split(proc.stdout))
            staged_additions = set(tracked) - in_head
            if staged_additions:
                # A staged addition normally ships with the commit that starts reading it, but an
                # export-ignore rule already present in the index will still omit it. Ask Git's
                # cached attribute view rather than exempting every path absent from HEAD -- about
                # the file AND every directory above it, each with its trailing slash, because
                # that is how `git archive` asks. A rule naming a directory (`held_dir`,
                # `held_dir/`) leaves each file inside it `unspecified`; only the directory's own
                # path reports it, and a `dir/` rule only with the slash (six rule styles measured
                # against `git archive`, 2026-10-04).
                asked = {
                    rel: [rel]
                    + ["/".join(rel.split("/")[:n]) + "/" for n in range(1, rel.count("/") + 1)]
                    for rel in staged_additions
                }
                proc = git(
                    "check-attr",
                    "-z",
                    "--cached",
                    "export-ignore",
                    "--",
                    *sorted({path for paths in asked.values() for path in paths}),
                )
                if proc.returncode != 0:
                    return failed(proc)
                attributes = _split(proc.stdout)
                if len(attributes) % 3:
                    return Guard(False, "`git check-attr` returned malformed NUL-delimited output")
                ignored = {
                    path
                    for path, attribute, value in zip(
                        attributes[0::3], attributes[1::3], attributes[2::3], strict=True
                    )
                    if attribute == "export-ignore" and value not in {"unspecified", "unset"}
                }
                for rel, paths in asked.items():
                    if ignored.intersection(paths):
                        found[rel] = "export-ignore"
            proc = git("archive", "--format=tar", "HEAD", "--", ".")
            if proc.returncode != 0:
                return failed(proc)
            with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as archive:
                # Every non-directory entry ships: a symlink is not `isfile()`, yet it travels.
                shipped = {member.name for member in archive.getmembers() if not member.isdir()}
            for rel in (set(tracked) & in_head) - shipped:
                found[rel] = "export-ignore"
    except (OSError, subprocess.SubprocessError) as exc:
        return Guard(False, f"git could not be run in {tests_dir}: {exc}")

    # Watch the path under each spelling a test can reach it by, so a symlinked parent cannot
    # turn a read into a miss.
    bases = {os.path.abspath(tests_dir), os.path.realpath(tests_dir)}
    watched = {
        os.path.normpath(os.path.join(base, rel)): (rel, why)
        for rel, why in found.items()
        for base in bases
    }
    if not found:
        return Guard(True, "nothing under tests/ is left out of `git archive HEAD tests`")
    return Guard(
        True, f"watching {len(found)} file(s) that `git archive HEAD tests` leaves out", watched
    )


_GUARD: Guard | None = None
# Module globals rather than attributes of _GUARD: the audit hook runs on every audited event in
# the process, so its fast path is two lookups and a return.
_WATCHED: dict[str, tuple[str, str]] = {}
_HITS: list[tuple[str, str]] = []
_HOOK_INSTALLED = False


def _audit(event: str, args: tuple) -> None:
    if event != "open" or not _WATCHED:
        return
    try:
        path = args[0]
        if isinstance(path, int):
            return
        hit = _WATCHED.get(os.path.abspath(os.fsdecode(path)))
        if hit is None:
            return
        what = effect(args[1], args[2])
        if what == "read":
            _HITS.append(hit)
        elif what == "truncate":
            # The test is writing this file, so whatever it reads back is its own output.
            for key in [k for k, v in _WATCHED.items() if v == hit]:
                del _WATCHED[key]
    except Exception:  # noqa: BLE001 -- an observer must never break the open it observes
        return


def describe(hits: list[tuple[str, str]], tests_name: str = "tests") -> str:
    head, *rest = hits
    more = f" (and {len(rest)} more below)" if rest else ""
    return "\n".join(
        [f"{tests_name}/{head[0]}: the exec mirror will not have this test input{more}"]
        + [f"  {tests_name}/{rel}: {WHY[why]}" for rel, why in hits]
        + [
            "orch-sync-mirror.sh ships tests/ as `git archive HEAD tests`, so this passes in a "
            "checkout and fails in ~/.codex/orchestrator-mirror after merge (tests/conftest.py)."
        ]
    )


def _charge(report: pytest.TestReport | pytest.CollectReport) -> None:
    """Fail the report for the phase in which a watched file was read."""
    if not _HITS:
        return
    hits = sorted(set(_HITS))
    _HITS.clear()
    text = describe(hits, TESTS_DIR.name)
    if report.failed:
        report.sections.append(("tracked test inputs", text))
    else:
        report.outcome = "failed"
        report.longrepr = text


_GATE_TEST_MODULE = re.compile(r"^tests/test_[^/]+\.py$")


def _gate_listed_test_modules() -> frozenset[str] | None:
    """Module paths named by PYTEST_ARGS, when the Gate's python-ci step sets it."""
    raw = os.environ.get("PYTEST_ARGS", "")
    if not raw.strip():
        return None
    listed: set[str] = set()
    for token in shlex.split(raw):
        path = token.split("::", 1)[0]
        if _GATE_TEST_MODULE.match(path):
            listed.add(path)
    return frozenset(listed)


def _modules_named_in_test_shards(root: Path) -> set[str] | None:
    """Modules main still lists; None when the list cannot be read, so that nothing is left out."""
    plan_path = root / "config" / "test-shards.json"
    if not plan_path.is_file():
        return set()
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(plan, dict):
        return None
    shards = plan.get("shards", [])
    if not isinstance(shards, list):
        return None
    named: set[str] = set()
    for group in (*shards, plan.get("untimed_modules", [])):
        if not isinstance(group, list) or not all(isinstance(m, str) for m in group):
            return None
        named.update(group)
    return named


def _leave_out_deleted_gate_tests(config: pytest.Config) -> None:
    """Drop missing test modules the Gate listed, not ones main still pins in test-shards.json."""
    gate_list = _gate_listed_test_modules()
    if gate_list is None:
        return
    root = Path(config.rootpath)
    missing = [
        arg
        for arg in config.args
        if (path := arg.split("::", 1)[0]) in gate_list and not (root / path).is_file()
    ]
    if not missing:
        return
    pinned = _modules_named_in_test_shards(root)
    if pinned is None:
        return
    to_drop = [arg for arg in missing if arg.split("::", 1)[0] not in pinned]
    if not to_drop:
        return
    remaining = [arg for arg in config.args if arg not in to_drop]
    would_run = any(
        not _GATE_TEST_MODULE.match(arg.split("::", 1)[0])
        or (root / arg.split("::", 1)[0]).is_file()
        for arg in remaining
    )
    if not would_run:
        return
    for arg in to_drop:
        print(f"left out {arg.split('::', 1)[0]}")
    config.args[:] = remaining


def pytest_configure(config: pytest.Config) -> None:
    global _GUARD, _HOOK_INSTALLED
    _leave_out_deleted_gate_tests(config)
    config.addinivalue_line(
        "markers",
        "needs_coverage_module: runs `python -m coverage`; skipped where the module is not installed "
        "(Gate's coverage-off shards), a failure where ORCH_REQUIRE_COVERAGE=1 (CI coverage shards)",
    )
    config.addinivalue_line(
        "markers",
        "needs_xdist: runs pytest with `-n`; skipped where pytest-xdist is not installed (a local "
        "interpreter), a failure on CI, where every job installs it",
    )
    config.addinivalue_line(
        "markers",
        "allows_real_gh: may call the real gh program (tests/conftest.py, #2177)",
    )
    config.addinivalue_line(
        "markers",
        "external_guard_direct: the test installs the external-operation guard itself, so the "
        "suite fixture stays out of its way and restoration can see the unpatched callables",
    )
    _GUARD = arm(TESTS_DIR)
    _WATCHED.clear()
    _WATCHED.update(_GUARD.watched)
    _HITS.clear()
    if _WATCHED and not _HOOK_INSTALLED:
        sys.addaudithook(_audit)  # cannot be removed; pytest_unconfigure empties what it watches
        _HOOK_INSTALLED = True


def pytest_unconfigure(config: pytest.Config) -> None:
    _WATCHED.clear()
    _HITS.clear()


# tryfirst makes these the OUTERMOST wrappers, so the verdict they write is the one reported.
@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]):
    outcome = yield
    _charge(outcome.get_result())
    _charge_ledger(outcome.get_result())


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_make_collect_report(collector: pytest.Collector):
    outcome = yield
    _charge(outcome.get_result())
    _charge_ledger(outcome.get_result())


def _count_ledger_writer(report) -> None:
    # Runs where reports are logged: in the session itself, or on the xdist controller, which
    # receives each worker's report with its user_properties.
    if any(name == LEDGER_WRITE_PROPERTY for name, _ in getattr(report, "user_properties", ())):
        _LEDGER_WRITERS.append(report.nodeid)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    _count_ledger_writer(report)


def pytest_collectreport(report: pytest.CollectReport) -> None:
    _count_ledger_writer(report)


def pytest_terminal_summary(terminalreporter) -> None:
    terminalreporter.write_line(
        ledger_summary_line(len(set(_LEDGER_WRITERS)), not_isolated=ledger_isolated())
    )
    if _GUARD is not None and (not _GUARD.armed or _GUARD.watched):
        state = "armed" if _GUARD.armed else "NOT CHECKED"
        terminalreporter.write_line(f"tracked test inputs: {state} -- {_GUARD.detail}")
    guards = sys.modules.get("advisor_external_guard")
    if guards is not None:
        unexpected = guards.suite_unexpected_total()
        if unexpected is not None:
            terminalreporter.write_line(f"external-operation attempts: {unexpected} unexpected")


# Repo-specific full-suite storage evidence. Copied standalone guard fixtures may omit
# this helper; their original guard behavior and test outcome stay unchanged.
def pytest_sessionstart(session):
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    session.config._owned_storage_rows = {
        "start": {"status": "unavailable", "reason": "helper_or_base_unavailable"}
    }
    try:
        import runpy

        helper = TESTS_DIR / "ci_storage_diagnostics.py"
        if helper.is_file():
            probe = runpy.run_path(str(helper))["snapshot"]
            base = session.config._tmp_path_factory.getbasetemp()
            session.config._owned_storage_probe = (probe, base)
            session.config._owned_storage_rows = {"start": probe(base)}
    except Exception:
        pass  # Diagnostics cannot change pytest admission or its original exit.


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    try:
        config = session.config
        rows = getattr(config, "_owned_storage_rows", None)
        if rows is None:
            return
        state = getattr(config, "_owned_storage_probe", None)
        rows["finish"] = {"status": "unavailable", "reason": "helper_or_base_unavailable"}
        if state is not None:
            probe, base = state
            rows["finish"] = probe(base)
        rows["exitstatus"] = int(exitstatus)
        if hasattr(config, "workeroutput"):
            config.workeroutput["owned_storage"] = rows
        else:
            import json

            reporter = config.pluginmanager.getplugin("terminalreporter")
            if reporter:
                reporter.write_line("CI_STORAGE_DIAGNOSTIC " + json.dumps(rows, sort_keys=True))
    except Exception:
        pass


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    try:
        import json

        rows = getattr(node, "workeroutput", {}).get("owned_storage")
        reporter = node.config.pluginmanager.getplugin("terminalreporter")
        if reporter:
            reporter.write_line(
                "CI_STORAGE_WORKER "
                + json.dumps(
                    {
                        "worker": node.gateway.id,
                        "diagnostic": rows,
                        "worker_error_present": error is not None,
                    },
                    sort_keys=True,
                )
            )
    except Exception:
        pass


@pytest.fixture
def tracked_inputs_guard() -> Guard | None:
    """The guard this session armed, for the test that asserts it armed where it should."""
    return _GUARD


@pytest.fixture(scope="session")
def _worktree_git_refusal_log(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("worktree-git") / "worktree-git-refusals.jsonl"


@pytest.fixture(autouse=True)
def _worktree_git_refusals_stay_in_the_test(_worktree_git_refusal_log, monkeypatch):
    """A refusal a test provokes is recorded in a scratch file, never in the live state dir.

    `worktree_git.run` appends every refusal to `$ORCH_STATE_DIR/worktree-git-refusals.jsonl`, and
    `verify.py` gives its children private copies of the ledger and the Brain only. Without this,
    each suite run would add rows to the log the weekly `switch_review` counts.
    """
    monkeypatch.setenv("ORCH_WORKTREE_GIT_REFUSAL_LOG", str(_worktree_git_refusal_log))


@pytest.fixture(autouse=True)
def _admission_preflight_runs_stay_in_the_test(tmp_path, monkeypatch):
    """A CLI preflight a test runs is recorded in a scratch file, never in the live state dir.

    `capability_admission --preflight` appends one line per run to
    `$ORCH_STATE_DIR/admission-preflight-runs.jsonl`, and `--scan-hits` counts those lines as the
    dedup scan's pass number. Without this, every suite run would add runs to it.
    """
    monkeypatch.setenv(
        "ORCH_ADMISSION_PREFLIGHT_RUNS", str(tmp_path / "admission-preflight-runs.jsonl")
    )


@pytest.fixture(autouse=True)
def _stated_repair_judgments_stay_in_the_test(tmp_path, monkeypatch):
    """A sweep a test runs keeps its readers' answers in a scratch file, never in the live one.

    `durability_sweep.sweep` saves the whole answer file at its end. Three test files replace the
    Brain but not the state dir, so a local run of them replaced the paid answers in
    `$ORCH_STATE_DIR/stated-repair-judgments.json` with `{}` or with a fixture row (2026-12-30).
    """
    monkeypatch.setenv(
        "ORCH_STATED_REPAIR_JUDGMENTS", str(tmp_path / "stated-repair-judgments.json")
    )


@pytest.fixture(scope="session")
def _claude_token_test_root(tmp_path_factory):
    return tmp_path_factory.mktemp("claude-token-fixtures")


@pytest.fixture(autouse=True)
def isolate_claude_token_history(monkeypatch, _claude_token_test_root):
    """Unit tests must supply Claude logs instead of reading the user's history.

    Capacity builds occur throughout the suite. The new fallback otherwise makes
    unrelated tests depend on gigabytes of changing local data. Producer tests
    override this directory with their own explicit fixtures; live acceptance is
    run separately through capacity.py pacing-report.
    """
    try:
        import pacing_usage
    except ModuleNotFoundError as exc:
        # The tracked-input guard copies this conftest into tiny synthetic repos.
        # There is no usage source to isolate when the module is absent there.
        if exc.name != "pacing_usage":
            raise
        return

    monkeypatch.setattr(pacing_usage, "CLAUDE_PROJECTS", _claude_token_test_root)
    monkeypatch.setenv("ORCH_CLAUDE_PROJECTS", str(_claude_token_test_root))


@pytest.fixture(autouse=True)
def isolate_feature_goals(request, tmp_path, monkeypatch):
    """Every test owns its goal-ledger history; only marked goal-ledger tests execute real reports.

    The history gets its own path override rather than a replaced `ORCH_STATE_DIR`: other tests use
    `tmp_path` as an agent workspace, and `adapters` refuses a workspace that IS the state dir.
    """
    import feature_goals

    monkeypatch.setenv(
        feature_goals.HISTORY_PATH_ENV, str(tmp_path / "feature-goals-history.jsonl")
    )
    if request.node.get_closest_marker("feature_goals_real") is None:
        monkeypatch.setattr(
            feature_goals, "report", lambda now=None, **kw: feature_goals.drift([], now)
        )


@pytest.fixture(autouse=True)
def isolated_advisor_runtime(request, monkeypatch):
    """Capability-advisor tests run against temporary runtime roots.

    The roots are installed before ``capability_advisor`` is imported
    (``advisor_hermetic.import_under_temporary_runtime``). This fixture repoints paths
    that import already captured, then monkeypatch restores them with the rest of the test.
    Copies of this conftest in synthetic repos have no advisor suite and never import the helper.
    """
    filename = Path(str(getattr(request.node, "path", request.node.fspath))).name
    if not (
        filename.startswith("test_capability_advisor_") or filename.startswith("test_advisor_")
    ):
        yield
        return
    try:
        import advisor_hermetic
    except ModuleNotFoundError:
        yield
        return
    with advisor_hermetic.activated(monkeypatch):
        yield advisor_hermetic.root()


@pytest.fixture(autouse=True)
def advisor_external_guard(request):
    """Block process and network calls in the capability-advisor suite.

    The guard records an attempt before it raises. Teardown restores the patched callables
    and fails if an unexpected attempt remains, including one whose exception the code under
    test caught. ``test_advisor_hermetic.py`` is excluded: it starts a real interpreter.
    A test marked ``external_guard_direct`` installs its own guard so it can see the
    unpatched callables. Copies of this conftest in synthetic repos have no guard module.
    """
    filename = Path(str(getattr(request.node, "path", request.node.fspath))).name
    if not (
        filename.startswith("test_capability_advisor_") or filename.startswith("test_advisor_")
    ):
        yield None
        return
    try:
        import advisor_external_guard as guards
    except ModuleNotFoundError:
        yield None
        return
    if not guards.in_advisor_suite(filename) or request.node.get_closest_marker(
        "external_guard_direct"
    ):
        yield None
        return
    guard = guards.ExternalOperationGuard()
    guard.open()
    try:
        yield guard
    finally:
        guard.close(tally=True)


def pytest_runtest_setup(item: pytest.Item) -> None:
    """Gate's sharded Python legs run with coverage OFF and do not install the tool.

    The CI coverage shards install it and set ORCH_REQUIRE_COVERAGE=1, so a missing module there is
    a failure rather than a silent loss of these tests.
    """
    if item.get_closest_marker("needs_xdist") is not None and not importlib.util.find_spec("xdist"):
        # 2026-12-08: two tests that start `python -m pytest -n N` failed on the owner's laptop
        # with "unrecognized arguments: -n", because its interpreter has no pytest-xdist. Every CI
        # job installs it (ci.yml pins 3.8.0; Gate's python legs install it too), so on CI a
        # missing module is still a failure, never a silent skip.
        if os.environ.get("CI") == "true":
            pytest.fail("CI=true but pytest-xdist is not installed; this test runs pytest -n")
        pytest.skip(f"pytest-xdist is not installed for {sys.executable}; this test runs pytest -n")
    if item.get_closest_marker("needs_coverage_module") is None:
        return
    if importlib.util.find_spec("coverage") is not None:
        return
    if os.environ.get("ORCH_REQUIRE_COVERAGE") == "1":
        pytest.fail("ORCH_REQUIRE_COVERAGE=1 but the coverage module is not installed")
    pytest.skip("coverage is not installed in this environment (coverage-off shard)")


@pytest.fixture(autouse=True)
def _no_live_gemini_full_split(monkeypatch, tmp_path):
    """The owner's live Gemini full-tier split reads a spec under ~/.codex/orchestrator/trials.
    A machine with that spec active must not assign arms inside unrelated dispatch tests."""
    try:
        import gemini_full_split
    except ImportError:  # a scratch project that copied this conftest without src/
        return

    monkeypatch.setattr(gemini_full_split, "SPEC_PATH", tmp_path / "no-gemini-full-split.json")
    monkeypatch.setattr(
        gemini_full_split, "STATE_PATH", tmp_path / "no-gemini-full-split-state.json"
    )


@pytest.fixture(autouse=True)
def _no_live_comparative_export(monkeypatch, tmp_path):
    """Isolate unrelated tests from any live ~/.codex/orchestrator route-weights export."""
    try:
        import router
    except ImportError:  # a scratch project that copied this conftest without src/
        return

    real_path = router._comparative_export_path
    ambient_path = real_path()
    isolated = tmp_path / "no-live-orchestrator-state"
    monkeypatch.setattr(router, "_DEFAULT_STATE_DIR", isolated)

    def isolated_export_path():
        resolved = real_path()
        if resolved == ambient_path:
            return isolated / router.ROUTE_WEIGHTS_EXPORT_NAME
        return resolved

    monkeypatch.setattr(router, "_comparative_export_path", isolated_export_path)
    monkeypatch.setattr(router, "_COMPARATIVE_EXPORT_CACHE", {})


@pytest.fixture(autouse=True)
def isolate_token_transcripts(request, monkeypatch):
    """Pacing pass 1 reads this machine's Claude and Codex transcripts (pacing_usage.token_share).

    Tests get a pool whose every token was the pacer's, which reduces pass 1 to the pre-2026-12-10
    total-band rule their fixtures were written for. Tests of token_share itself (named
    `test_token_share_*`) get the real reader and pass their own transcript roots.
    """
    if request.node.name.startswith("test_token_share"):
        return
    try:
        import pacing_usage
    except ModuleNotFoundError:
        return
    monkeypatch.setattr(
        pacing_usage,
        "token_share",
        lambda pool, start, end, **_: {"total": 1.0, "dispatched": 1.0, "share": 1.0},
    )
