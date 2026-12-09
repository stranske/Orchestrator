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

import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tarfile
from dataclasses import dataclass, field
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolate_agy_quota_poll(tmp_path, monkeypatch):
    try:
        import agy_fallback
    except ModuleNotFoundError as exc:
        if exc.name != "agy_fallback":
            raise
        return

    monkeypatch.setattr(agy_fallback, "POLL", tmp_path / "agy-usage.json")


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


def pytest_configure(config: pytest.Config) -> None:
    global _GUARD, _HOOK_INSTALLED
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


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_make_collect_report(collector: pytest.Collector):
    outcome = yield
    _charge(outcome.get_result())


def pytest_terminal_summary(terminalreporter) -> None:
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
