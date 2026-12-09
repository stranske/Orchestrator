"""The Gate's python-ci configuration must stay honest: no silent skips, no drifting constants.

Every check here reads a committed file. None needs Ruff, Black, mypy or a populated capability
ledger installed, so none of them skips on any machine — deliberately. `verify.py` bounds skipping
with a ceiling, and the cheapest way to respect that budget is to write checks that never need it.

What these tests defend, and why each one has a scar behind it:

1.  **The pin file exists and pins exactly.** Its absence is what actually failed every python-ci
    job on this repo until 2026-08-23 — all five jobs died at the shared install step with
    "refusing to install unpinned tooling", so Ruff, Black and mypy had never run here at all. It
    reads as lint debt and is not.
2.  **The line length is one number, not three.** The Gate's format job and Autofix both hardcode
    `black --line-length 100`; `ruff.toml` and `scripts/ci_lint_baseline.py` must agree with them.
    A mismatched pair of literals is this workspace's most-repeated defect shape.
3.  **`ruff.toml` keeps an explicit `select`.** That declaration is what makes both surfaces apply
    the SAME rule set. Lose it and the Gate silently reverts to `--select E4,E7,E9,F` while Autofix
    reverts to Ruff 0.16's much wider default — the disagreement that produced four 143-file
    `chore(autofix)` commits on PR #42.
4.  **A disabled check states its blocking AND drainable quantity.** An error count alone reads
    as be-patient; the same count with "drainable 0 per PR" beside it reads as a deadlock. The
    pair is the diagnosis.
5.  **One literal per toggle.** The `with:` block and the `summary` job's coverage branch both read
    `needs.detect.outputs.*`, so a second hardcoded `false` would be a literal that can drift.
6.  **The recorded baseline moves with the pins.** The counts are version-specific, so bumping a
    pin without re-measuring must go red rather than quietly re-describing a toolchain nobody runs.
7.  **The mypy config never silences an error code.** It lives in `pyproject.toml` now; CI
    passes `--config-file pyproject.toml` whenever that file exists. Fifteen `disable_error_code` entries would cover
    603 of the 608 findings and produce a green job that checks nothing.
8.  **A citation names a file that is there.** These configs are prose-heavy on purpose: each
    tells the next reader where to re-measure before touching a pin. The pin file shipped citing
    `docs/ci/LINT_BASELINE.md` while the real path was `docs/CI_LINT_BASELINE.md`, so the single
    pointer to the baseline led nowhere — and prose is what no other check here reads. Scoped to
    the two files this repo OWNS; `pr-00-gate.yml` is synced from upstream and its unresolved
    script references are properly guarded (`hashFiles(...) != ''` with a named skip), so
    including it would only add noise, and a test that cries wolf gets waived.

DELIBERATE BREAK -> REVERT, performed 2026-08-23 (see `test_one_line_length_constant`):
changing `ruff.toml`'s `line-length = 100` to `88` failed exactly that test with
"ruff.toml line-length is 88 but the Gate and Autofix both pass --line-length 100"; reverting
restored a byte-identical file and the test passed again. The assertion is load-bearing, not
decorative. Repeated 2026-08-23 for `test_every_cited_repo_path_resolves`: restoring the original
`docs/ci/LINT_BASELINE.md` citation failed it with
"autofix-versions.env paragraph at line 23 cites docs/ci/LINT_BASELINE.md"; reverting passed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import env_prereq

# Repo-root files, resolved through the shared rule rather than a local `parent.parent`:
# these tests live in `tests/` while the things they assert on live at the checkout root.
import paths

HERE = paths.REPO_ROOT
GATE = HERE / ".github" / "workflows" / "pr-00-gate.yml"
PINS = HERE / ".github" / "workflows" / "autofix-versions.env"
RUFF_TOML = HERE / "ruff.toml"
PYPROJECT = HERE / "pyproject.toml"  # mypy config moved here; CI reads only this when it exists
BASELINE_DOC = HERE / "docs" / "CI_LINT_BASELINE.md"
BASELINE_SCRIPT = HERE / "scripts" / "ci_lint_baseline.py"

# Only the two files this repo owns and hand-maintains. `GATE` is synced from upstream, and every
# unresolved script path in it sits behind an explicit guard, so it is deliberately not scanned.
CITING_FILES = (PINS, RUFF_TOML)
# A repo-relative path to something committed here. Bare filenames are not matched: `ruff.toml`
# citing `test_ci_gate_config.py` is a name, not a path, and needs no directory to resolve.
CITED_REPO_PATH = re.compile(r"(?<![\w./-])((?:docs|scripts|tools)/[\w./-]+\.(?:md|py|json|toml))")
# Naming the upstream repo marks a path as belonging to THAT tree, so it must not be resolved
# against this checkout. Scoped per PARAGRAPH, not per line: the prose wraps, and
# `docs/ci/WORKFLOWS.md` is quoted three lines below the sentence that says whose doc it is.
UPSTREAM_REPO = "stranske/Workflows"

# The value `reusable-10-ci-python.yml` and `reusable-18-autofix.yml` both hardcode on their Black
# command lines. Named once here; every other copy in this repo is asserted against it.
GATE_BLACK_LINE_LENGTH = 100

# `require_exact_pin` in the reusable workflow demands these two whatever the toggles say, so their
# absence breaks the tests job even with every check turned off.
PINS_REQUIRED_ALWAYS = ("PYTEST_VERSION", "PYTEST_XDIST_VERSION")
# Needed by the checks that are currently ON.
PINS_REQUIRED_FOR_ENABLED_CHECKS = ("RUFF_VERSION", "BLACK_VERSION")
# Not required today, but carried so that flipping a toggle is a one-line change rather than a
# rediscovery of this whole failure mode.
PINS_EXPECTED_FOR_FUTURE_TOGGLES = (
    "MYPY_VERSION",
    "ISORT_VERSION",
    "DOCFORMATTER_VERSION",
    "PYTEST_COV_VERSION",
    "COVERAGE_VERSION",
)

EXACT_VERSION = re.compile(r"^\d+\.\d+(\.\d+)?$")


def _read_json_fixture(path: Path) -> object:
    """Load a strictly valid JSON fixture."""
    return json.loads(path.read_text(encoding="utf-8"))


def require_checkout() -> None:
    """Skip, naming what is missing, when this tree is the exec mirror rather than a checkout.

    Note what is gated and what is NOT. The gate is the presence of the repository DIRECTORIES the
    mirror never receives; the assertions inside each test still cover whether the specific FILE is
    there. Gating on `autofix-versions.env` itself would have made
    `test_pin_file_exists_and_pins_exactly` unable to fail — a check whose clear path is blocked by
    the very thing it measures, which is the defect this whole change exists to fix, reproduced
    inside its own test. Measuring window: is this a checkout. Draining window: is the file present.
    """
    env_prereq.require(env_prereq.repo_files_absent(".github/workflows", "docs", "scripts"))


def read_pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in PINS.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        pins[key.strip()] = value.strip()
    return pins


def toggles_script() -> str:
    """The `Compute Python CI toggles` heredoc — the single source for every python-ci toggle."""
    text = GATE.read_text(encoding="utf-8")
    match = re.search(r"python - <<'PY'\n(.*?)\n          PY\n", text, re.S)
    assert match, "the toggles heredoc moved; this test can no longer read the toggle source"
    return match.group(1)


def python_ci_with_block() -> str:
    text = GATE.read_text(encoding="utf-8")
    match = re.search(r"\n  python-ci:\n(.*?)\n  [a-z][a-z0-9-]*:\n", text, re.S)
    assert match, "the python-ci job moved; this test can no longer read its `with:` block"
    return match.group(1)


def comment_paragraphs(text: str) -> list[tuple[int, str]]:
    """Split prose into blank-line-separated blocks, each tagged with its first line number.

    A citation belongs to the paragraph that frames it, which is why the upstream marker is
    searched per block rather than per line.
    """
    blocks: list[tuple[int, str]] = []
    current: list[str] = []
    start = 1
    for lineno, line in enumerate(text.splitlines(), 1):
        if line.strip() in ("#", ""):
            if current:
                blocks.append((start, "\n".join(current)))
                current = []
            start = lineno + 1
        else:
            if not current:
                start = lineno
            current.append(line)
    if current:
        blocks.append((start, "\n".join(current)))
    return blocks


def test_pin_file_exists_and_pins_exactly():
    require_checkout()
    assert PINS.is_file(), (
        f"{PINS.relative_to(HERE)} is missing. reusable-10-ci-python.yml exits 1 in its shared "
        "install step without it, so lint-ruff, lint-format, typecheck-mypy, python 3.12 and "
        "python 3.13 all fail BEFORE any tool runs. Turning the toggles off does not help: pytest "
        "and pytest-xdist pins are required unconditionally. Copy the file from "
        "stranske/Workflows/.github/workflows/autofix-versions.env "
        "(see stranske/Workflows docs/ci/WORKFLOWS.md line 83)."
    )
    pins = read_pins()
    for key in PINS_REQUIRED_ALWAYS + PINS_REQUIRED_FOR_ENABLED_CHECKS:
        assert key in pins, f"{key} missing from {PINS.name}; the install step requires it"
    for key in PINS_EXPECTED_FOR_FUTURE_TOGGLES:
        assert key in pins, (
            f"{key} missing from {PINS.name}. It is not needed while its check is off, but "
            "carrying it means flipping that toggle stays a one-line change."
        )
    for key, value in pins.items():
        assert EXACT_VERSION.match(value), (
            f"{key}={value!r} is not an exact version. The workflow's `require_exact_pin` rejects "
            "anything without `==`, and an unpinned tool would silently change what the Gate "
            "measures — Ruff 0.16 widened its own default from 37 findings here to 733."
        )


def test_one_line_length_constant():
    """`ruff.toml`, the baseline script and the two upstream workflows must all say 100."""
    require_checkout()
    config = tomllib.loads(RUFF_TOML.read_text(encoding="utf-8"))
    assert config.get("line-length") == GATE_BLACK_LINE_LENGTH, (
        f"ruff.toml line-length is {config.get('line-length')} but the Gate and Autofix both pass "
        f"--line-length {GATE_BLACK_LINE_LENGTH}. Reformatting at Black's default 88 rewrites 184 "
        "files here instead of 2, and fights this repo's aligned multi-line strings — that mismatch "
        "what produced the +20,562/-11,089 churn commits. Change all of them or none."
    )
    script = BASELINE_SCRIPT.read_text(encoding="utf-8")
    assert f"GATE_LINE_LENGTH = {GATE_BLACK_LINE_LENGTH}" in script, (
        f"{BASELINE_SCRIPT.name} no longer measures at {GATE_BLACK_LINE_LENGTH} columns, so its "
        "reported format debt would not be the debt the Gate reports."
    )


def test_ruff_config_declares_an_explicit_selection():
    """Without `select`, both CI surfaces silently fall back to DIFFERENT default rule sets."""
    require_checkout()
    config = tomllib.loads(RUFF_TOML.read_text(encoding="utf-8"))
    lint = config.get("lint", {})
    selection = lint.get("select", lint.get("extend-select", config.get("select")))
    assert selection, (
        "ruff.toml declares no `select`. reusable-10-ci-python.yml checks for exactly that key to "
        "decide whether a consumer owns its rule set; without it the Gate reverts to "
        "`--select E4,E7,E9,F` while Autofix's bare `ruff check --fix` reverts to Ruff 0.16's much "
        "wider default. The two then disagree again, and Autofix resumes rewriting the tree to "
        "satisfy rules the Gate never checks."
    )


def test_every_bounded_or_disabled_toggle_states_blocking_and_drainable():
    """A gate that cannot say what would clear it is already defective.

    ALL FIVE TOGGLES ARE NOW ON. `typecheck` was the last one forced off, and it went on when the
    src/ move scoped the Gate to 99 modules and pyproject.toml's per-module override list made the
    remaining findings exempt BY NAME — so the check runs over the clean modules today instead of
    over nothing. That does not retire this expectation, it moves it: a toggle that is ON but
    BOUNDED owes exactly the same three fields as one that is off, because "on" over a scoped
    subset can hide as much as "off" if the scope is not stated. So the annotation requirement now
    binds on any toggle that is disabled OR whose comment describes a bound, and the test asserts
    at least one such toggle exists — otherwise it would pass vacuously the moment someone deleted
    every annotation.
    """
    require_checkout()
    script = toggles_script()
    disabled = re.findall(r"^\s*([a-z_]+) = False\s*$", script, re.M)
    # A toggle whose annotation block claims a bound is held to the same standard as a disabled one.
    bounded = [
        name
        for name in re.findall(r"^\s*([a-z_]+) = RUN_CORE\s*$", script, re.M)
        if "drainable:" in script.split(f"{name} = RUN_CORE")[0].rsplit("\n\n", 1)[-1]
    ]
    annotated = disabled + bounded
    assert annotated, (
        "no toggle in the `Compute Python CI toggles` step is either forced off or annotated with a "
        "bound. Every check being unconditionally on is a legitimate end state — but then the "
        "blocking/drainable annotations have been deleted, and this test is the only thing that "
        "required them, so re-read the step before deleting this expectation."
    )
    for name in annotated:
        marker = " = False" if name in disabled else " = RUN_CORE"
        # The annotation block for a toggle is the comment run immediately above its assignment.
        block = script.split(f"{name}{marker}")[0].rsplit("\n\n", 1)[-1]
        for field in ("blocking:", "drainable:", "drains by:"):
            assert field in block, (
                f"the `{name}{marker}` toggle does not state `{field}` in the comment above it. "
                "Both quantities belong in the same place: an error count alone reads as "
                "be-patient, the same count with 'drainable 0 per PR' beside it reads as the "
                "deadlock it is. See "
                f"{BASELINE_DOC.relative_to(HERE)}."
            )


def test_the_with_block_holds_no_second_toggle_literal():
    """Reusable checks follow detect, except subset coverage which must stay hard-disabled."""
    require_checkout()
    block = python_ci_with_block()
    for name in ("lint", "format_check", "typecheck", "run-mypy"):
        match = re.search(rf"^      {re.escape(name)}: (.+)$", block, re.M)
        assert match, f"the python-ci `with:` block no longer passes `{name}`"
        value = match.group(1).strip()
        assert value.startswith("${{") and "needs.detect.outputs" in value, (
            f"`{name}: {value}` hardcodes a value in the `with:` block. Every toggle must read the "
            "one computed in `detect`, because the `summary` job's coverage branch reads the same "
            "output — two literals for one decision is how the measuring window stops matching the "
            "draining window."
        )
    assert re.search(r"^      coverage: false$", block, re.M)
    assert re.search(r"^      enable-soft-gate: false$", block, re.M)
    assert "coverage-python-version:" not in block
    assert "verify.py aggregate" in block


def test_baseline_doc_records_every_disabled_check_with_both_quantities():
    require_checkout()
    assert BASELINE_DOC.is_file(), f"{BASELINE_DOC.relative_to(HERE)} is missing"
    doc = BASELINE_DOC.read_text(encoding="utf-8")
    for name in re.findall(r"^\s*([a-z_]+) = False\s*$", toggles_script(), re.M):
        assert name in doc, (
            f"`{name}` is disabled in the Gate but {BASELINE_DOC.name} does not mention it. The "
            "recorded baseline is where a reader finds the count and the drain."
        )
    for field in ("blocking", "drainable", "drains by"):
        assert field in doc.lower(), f"{BASELINE_DOC.name} never states `{field}`"


def _baseline_mismatch(doc, pins):
    """Match one complete toolchain, never a mixture of measurements.

    Returns None on a match, else the diagnostic. The diagnostic names the differing pins against
    the closest complete measurement first: CI truncates a long assertion line, and a message that
    led with the whole pin dict hid which pins needed re-measuring (#1291)."""
    required = {
        "ruff",
        "black",
        "mypy",
        "pytest",
        "isort",
        "docformatter",
        "pytest-cov",
        "pytest-xdist",
        "coverage",
    }
    closest = None
    for marker in re.findall(r"<!--\s*measured-with:\s*(.*?)\s*-->", doc):
        measured = dict(pair.split("=", 1) for pair in marker.split())
        if not required <= measured.keys():
            continue
        differing = [
            f"{key} pinned {pins.get(key, 'missing')}, measured {version}"
            for tool, version in sorted(measured.items())
            if pins.get(key := f"{tool.upper().replace('-', '_')}_VERSION") != version
        ]
        if not differing:
            return None
        if closest is None or len(differing) < len(closest):
            closest = differing
    unmeasured = "; ".join(closest) if closest else "no complete nine-tool measurement exists"
    return (
        f"{BASELINE_DOC.name} has no complete measured toolchain matching {PINS.name}. "
        f"Unmeasured pins against the closest measurement: {unmeasured}. "
        "Re-run scripts/ci_lint_baseline.py with these exact pins and retain its measurements."
    )


def _has_measured_baseline(doc, pins):
    return _baseline_mismatch(doc, pins) is None


_NINE_TOOLS = (
    "ruff",
    "black",
    "mypy",
    "pytest",
    "isort",
    "docformatter",
    "pytest-cov",
    "pytest-xdist",
    "coverage",
)


ISSUE_1653_MEASUREMENT = HERE / "docs" / "evidence" / "issue-1653" / "measurement.json"
ISSUE_1657_PR_1649_CI_EVIDENCE = HERE / "tests" / "fixtures" / "issue-1657-pr-1649-ci-evidence.json"
ISSUE_1657_PR_1649_LOCAL_GATE = (
    HERE / "tests" / "fixtures" / "issue-1657-pr-1649-local-gate-replay.json"
)
ISSUE_1657_PR_1649_SYNC_CORE_CLASSIFICATION = (
    HERE / "tests" / "fixtures" / "issue-1657-pr-1649-sync-core-classification.json"
)
ISSUE_1657_PR_TASK_RECONCILIATION = (
    HERE / "tests" / "fixtures" / "issue-1657-pr-task-reconciliation.json"
)
ISSUE_1657_PR_BODY_TASK_CHECKBOXES = (
    HERE / "tests" / "fixtures" / "issue-1657-pr-body-task-checkboxes.md"
)
GH_PR_CHECKS_1649_COMMAND = "gh pr checks 1649 --repo stranske/Orchestrator --json name,state,link"

_ISSUE_1657_TASKS_ORDER = (
    "write_evidence_run_record",
    "write_local_test_record",
    "write_sync_core_classification_record",
)
_ISSUE_1657_ADDITIONAL_PR_TASK_ORDER = (
    "write_evidence_run_record",
    "write_local_test_record",
    "write_sync_core_classification_record",
    "verify_evidence_check_passed_on_recorded_head",
    "verify_local_test_exit_zero",
    "verify_deliberate_break_output_revisions",
    "verify_sync_core_classifies_without_finding",
)
_ISSUE_1657_ACCEPTANCE_CHECKBOX_ORDER = (
    "acceptance_a1_evidence_check_passed",
    "acceptance_a2_local_test_and_deliberate_break",
    "acceptance_a2_local_test_and_deliberate_break",
    "acceptance_a3_sync_core_classification",
)


def _gh_run_view_command(run_id: int) -> str:
    """Canonical gh run view invocation recorded on the #1649 Evidence fixture."""
    return (
        f"gh run view {run_id} --repo stranske/Orchestrator " "--json conclusion,headSha,status,url"
    )


def _issue_1657_repo_gate_test_command(executable: str = sys.executable) -> str:
    return (
        f"{shlex.quote(executable)} -m pytest "
        "tests/test_ci_gate_config.py::test_baseline_accepts_measured_sync_pr_1649_toolchain "
        '-v -m "not slow"'
    )


ISSUE_1657_REPO_GATE_TEST_COMMAND = _issue_1657_repo_gate_test_command()

# Whole-file subprocess replays must not pull in #1657 git-blob / nested-replay tests.
_SUBPROCESS_WHOLE_CONFIG_EXCLUDE = (
    "not test_baseline_accepts_measured_sync_pr_1403_toolchain and "
    "not test_baseline_accepts_measured_sync_pr_1578_toolchain and "
    "not test_baseline_accepts_measured_sync_pr_1649_toolchain and "
    "not test_issue_1657_"
)


def require_git() -> None:
    """Skip when git cannot answer for this tree (flat exec mirror, file copy)."""
    env_prereq.require(env_prereq.git_repo_absent())


def _pytest_invocation_tail(command: str) -> tuple[str, ...]:
    parts = shlex.split(command)
    assert len(parts) >= 3 and parts[1:3] == [
        "-m",
        "pytest",
    ], f"expected `python -m pytest ...`, got {command!r}"
    return tuple(parts[3:])


def _markers_output_revision(
    result: subprocess.CompletedProcess[str],
    *,
    markers: tuple[str, ...],
) -> str:
    combined = result.stdout + result.stderr
    for marker in markers:
        if marker not in combined:
            raise AssertionError(f"missing marker {marker!r} in:\n{combined}")
    payload = json.dumps(
        {"exit_code": result.returncode, "markers": markers},
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _git_blob_sha(path: Path) -> str:
    return subprocess.run(
        ["git", "hash-object", str(path)],
        cwd=HERE,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _sync_pr_1649_gate_subprocess_phases(
    tmp_path: Path,
    *,
    doc: str,
    pins: dict[str, str],
) -> dict[str, dict[str, object]]:
    """Subprocess replay used by the #1649 gate test and its local evidence record."""
    pin_file = tmp_path / "autofix-versions.env"
    baseline_doc = tmp_path / "CI_LINT_BASELINE.md"
    pin_file.write_text(
        "\n".join(f"{key}={value}" for key, value in pins.items()) + "\n",
        encoding="utf-8",
    )
    baseline_doc.write_text(doc, encoding="utf-8")
    plugin = tmp_path / "pending_baseline.py"
    plugin.write_text(
        "from pathlib import Path\n"
        "import test_ci_gate_config as gate\n\n"
        "gate.PINS = Path(__file__).with_name('autofix-versions.env')\n"
        "gate.BASELINE_DOC = Path(__file__).with_name('CI_LINT_BASELINE.md')\n",
        encoding="utf-8",
    )
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env.update(
        {
            "PYTHONPATH": os.pathsep.join(
                str(path) for path in (tmp_path, HERE / "src", HERE, HERE / "tests")
            ),
            "PYTEST_ADDOPTS": "",
        }
    )
    replay_exclude = _SUBPROCESS_WHOLE_CONFIG_EXCLUDE
    gate_file = HERE / "tests" / "test_ci_gate_config.py"

    def run_gate(*, whole_config: bool = False) -> subprocess.CompletedProcess[str]:
        target = (
            ["-k", replay_exclude, str(gate_file)]
            if whole_config
            else [f"{gate_file}::test_baseline_was_measured_with_the_pinned_versions"]
        )
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-v",
                "-m",
                "not slow",
                "-p",
                "pending_baseline",
                *target,
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    whole = run_gate(whole_config=True)
    assert whole.returncode == 0, whole.stdout + whole.stderr
    assert "test_baseline_was_measured_with_the_pinned_versions PASSED" in whole.stdout
    assert "test_pin_file_exists_and_pins_exactly PASSED" in whole.stdout
    assert "deselected" in whole.stdout
    whole_markers = (
        "test_baseline_was_measured_with_the_pinned_versions PASSED",
        "test_pin_file_exists_and_pins_exactly PASSED",
        "deselected",
    )
    phases: dict[str, dict[str, object]] = {
        "whole_config": {
            "exit_code": whole.returncode,
            "output_revision": _markers_output_revision(whole, markers=whole_markers),
            "markers": whole_markers,
        }
    }

    stale = doc.replace("black=26.12.0", "black=26.10.1")
    baseline_doc.write_text(stale, encoding="utf-8")
    broken = run_gate()
    assert broken.returncode == 1, broken.stdout + broken.stderr
    assert "test_baseline_was_measured_with_the_pinned_versions FAILED" in broken.stdout
    assert "1 failed" in broken.stdout
    message = _baseline_mismatch(stale, pins)
    assert message is not None
    assert message in broken.stdout
    break_markers = (
        "test_baseline_was_measured_with_the_pinned_versions FAILED",
        "1 failed",
        "BLACK_VERSION pinned 26.12.0, measured 26.10.1",
    )
    phases["deliberate_break"] = {
        "exit_code": broken.returncode,
        "output_revision": _markers_output_revision(broken, markers=break_markers),
        "markers": break_markers,
        "break": "stale measured-with black marker 26.12.0 -> 26.10.1",
    }

    baseline_doc.write_text(doc, encoding="utf-8")
    restored = run_gate()
    assert restored.returncode == 0, restored.stdout + restored.stderr
    assert "1 passed" in restored.stdout
    restored_markers = ("1 passed",)
    phases["restored"] = {
        "exit_code": restored.returncode,
        "output_revision": _markers_output_revision(restored, markers=restored_markers),
        "markers": restored_markers,
    }
    return phases


def proposed_pins_from_issue_1653_measurement(
    record: Path = ISSUE_1653_MEASUREMENT,
) -> dict[str, str]:
    """Nine-pin bundle measured for sync PR #1649 before Maint 52 updates autofix-versions.env."""
    payload = json.loads(record.read_text(encoding="utf-8"))
    pins = payload["report"]["pins"]
    for tool in _NINE_TOOLS:
        key = f"{tool.upper().replace('-', '_')}_VERSION"
        if pins.get(key) is None:
            raise AssertionError(f"missing {key} in {record}")
    return pins


def test_baseline_was_measured_with_the_pinned_versions():
    """The counts are version-specific, so a pin bump without a re-measure must go red."""
    require_checkout()
    doc = BASELINE_DOC.read_text(encoding="utf-8")
    pins = read_pins()
    mismatch = _baseline_mismatch(doc, pins)
    assert mismatch is None, mismatch


def test_baseline_accepts_measured_sync_pr_1649_toolchain(tmp_path):
    """Replay sync PR #1649 pins against the recorded baseline; break stale Black marker."""
    require_checkout()
    measurement = json.loads(ISSUE_1653_MEASUREMENT.read_text(encoding="utf-8"))
    report = measurement["report"]
    pins = report["pins"]
    expected_versions = {
        tool: pins[f"{tool.upper().replace('-', '_')}_VERSION"] for tool in _NINE_TOOLS
    }
    assert report["installed_versions"] == expected_versions
    assert report["problems"] == []
    checks = {check["check"]: check for check in report["checks"]}
    assert set(checks) == {"lint-ruff", "lint-format", "typecheck-mypy", "coverage"}
    for check in checks.values():
        assert check["blocking"] == 0, check
        assert check["drainable"] == 0, check
    assert pins["BLACK_VERSION"] == "26.12.0"
    doc = BASELINE_DOC.read_text(encoding="utf-8")

    _sync_pr_1649_gate_subprocess_phases(tmp_path, doc=doc, pins=pins)


def test_issue_1657_pr_1649_ci_evidence_record_matches_measurement():
    """Issue #1657 Evidence run record stays aligned with the #1649 pin measurement."""
    require_checkout()
    evidence = _read_json_fixture(ISSUE_1657_PR_1649_CI_EVIDENCE)
    measurement = json.loads(ISSUE_1653_MEASUREMENT.read_text(encoding="utf-8"))
    assert evidence["sync_pr"] == measurement["proposed_pins_pr"] == 1649
    assert evidence["regenerated_head_sha"] == measurement["proposed_pins_head"]
    assert evidence["named_check"] == "verify.py aggregate + combined coverage"
    if evidence["acceptance_evidence_check_passed"]:
        assert evidence["check_conclusion"] == "success"
    else:
        assert evidence["check_conclusion"] in {
            "failure",
            "cancelled",
            "timed_out",
            "action_required",
        }


def test_issue_1657_pr_1649_ci_evidence_record_matches_workflow_discovery():
    """Evidence run record matches gh pr checks / gh run view fields for the named check."""
    require_checkout()
    evidence = _read_json_fixture(ISSUE_1657_PR_1649_CI_EVIDENCE)
    discovery = evidence["gh_pr_checks_discovery"]
    assert discovery["name"] == evidence["named_check"]
    assert discovery["state"] == evidence["check_conclusion"]
    assert str(evidence["workflow_run_id"]) in discovery["link"]
    assert evidence["regenerated_head_sha"] == discovery["head_sha"]
    assert evidence["check_run_id"] == discovery["check_run_id"]
    assert evidence["workflow_run_url"].startswith(
        "https://github.com/stranske/Orchestrator/actions/runs/"
    )


def _named_check_discovery_from_check_runs(
    check_runs: list[dict[str, object]],
    *,
    named_check: str,
    head_sha: str,
) -> dict[str, object]:
    """Shape recorded from `gh pr checks` for one named check on a commit."""
    match = next((row for row in check_runs if row.get("name") == named_check), None)
    if match is None:
        raise AssertionError(f"no check named {named_check!r} on commit {head_sha}")
    conclusion = str(match.get("conclusion") or "")
    details_url = str(match.get("details_url") or "")
    run_id = ""
    job_id = ""
    if "/actions/runs/" in details_url:
        tail = details_url.split("/actions/runs/", 1)[1]
        run_id, _, job_tail = tail.partition("/job/")
        if "/job/" in details_url:
            job_id = job_tail
    return {
        "name": named_check,
        "state": conclusion,
        "link": details_url,
        "head_sha": head_sha,
        "check_run_id": match.get("id"),
        "located_with": GH_PR_CHECKS_1649_COMMAND,
        "workflow_run_id": int(run_id) if run_id.isdigit() else run_id,
        "workflow_job_id": int(job_id) if job_id.isdigit() else job_id,
    }


def _github_workflow_run(run_id: int) -> dict[str, object]:
    url = f"https://api.github.com/repos/stranske/Orchestrator/actions/runs/{run_id}"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "orchestrator-issue-1657-ci-evidence-test",
        },
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        payload = json.loads(response.read().decode())
    if not isinstance(payload, dict):
        raise RuntimeError(f"unexpected GitHub workflow-run payload for run {run_id}")
    return payload


def _github_pull_request_head(pull_number: int) -> str:
    url = f"https://api.github.com/repos/stranske/Orchestrator/pulls/{pull_number}"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "orchestrator-issue-1657-ci-evidence-test",
        },
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        payload = json.loads(response.read().decode())
    if not isinstance(payload, dict):
        raise RuntimeError(f"unexpected GitHub pull payload for #{pull_number}")
    head = payload.get("head")
    if not isinstance(head, dict):
        raise RuntimeError(f"pull #{pull_number} missing head")
    sha = head.get("sha")
    if not isinstance(sha, str) or not sha:
        raise RuntimeError(f"pull #{pull_number} missing head.sha")
    return sha


def _github_commit_check_runs(head_sha: str) -> list[dict[str, object]]:
    url = (
        "https://api.github.com/repos/stranske/Orchestrator/commits/"
        f"{head_sha}/check-runs?per_page=100"
    )
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "orchestrator-issue-1657-ci-evidence-test",
        },
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        payload = json.loads(response.read().decode())
    runs = payload.get("check_runs")
    if not isinstance(runs, list):
        raise RuntimeError(f"unexpected GitHub check-runs payload for {head_sha}")
    return runs


def test_issue_1657_pr_1649_ci_evidence_record_matches_github_check_runs():
    """Evidence run record matches the public GitHub Check Runs API for the named check."""
    require_checkout()
    evidence = _read_json_fixture(ISSUE_1657_PR_1649_CI_EVIDENCE)
    head_sha = evidence["regenerated_head_sha"]
    named_check = evidence["named_check"]
    try:
        check_runs = _github_commit_check_runs(head_sha)
    except (urllib.error.URLError, TimeoutError, RuntimeError) as exc:
        pytest.skip(f"github check-runs API unavailable: {exc}")

    match = next((row for row in check_runs if row.get("name") == named_check), None)
    assert match is not None, f"no check named {named_check!r} on commit {head_sha}"
    assert match.get("id") == evidence["check_run_id"]
    assert match.get("conclusion") == evidence["check_conclusion"]
    details_url = str(match.get("details_url") or "")
    assert str(evidence["workflow_run_id"]) in details_url
    assert evidence["regenerated_head_sha"] == head_sha


def test_issue_1657_pr_1649_ci_evidence_record_matches_gh_run_view():
    """Evidence run record matches gh run view fields for the named check workflow."""
    require_checkout()
    evidence = _read_json_fixture(ISSUE_1657_PR_1649_CI_EVIDENCE)
    run_view = evidence["gh_run_view"]
    assert run_view["located_with"] == _gh_run_view_command(int(evidence["workflow_run_id"]))
    assert run_view["head_sha"] == evidence["regenerated_head_sha"]
    assert run_view["conclusion"] == evidence["check_conclusion"]
    assert run_view["named_check_conclusion"] == evidence["check_conclusion"]
    assert str(evidence["workflow_run_id"]) in run_view["url"]
    try:
        observed = _github_workflow_run(int(evidence["workflow_run_id"]))
    except (urllib.error.URLError, TimeoutError, RuntimeError, ValueError) as exc:
        pytest.skip(f"github workflow-run API unavailable: {exc}")

    assert observed.get("head_sha") == run_view["head_sha"] == evidence["regenerated_head_sha"]
    assert observed.get("conclusion") == run_view["conclusion"] == evidence["check_conclusion"]
    assert observed.get("status") == run_view["status"]
    assert str(observed.get("html_url") or "") == run_view["url"]


def test_issue_1657_pr_1649_ci_evidence_discovery_matches_github_check_runs():
    """gh_pr_checks_discovery fields match a live GitHub Check Runs API read."""
    require_checkout()
    evidence = _read_json_fixture(ISSUE_1657_PR_1649_CI_EVIDENCE)
    discovery = evidence["gh_pr_checks_discovery"]
    assert discovery["located_with"] == GH_PR_CHECKS_1649_COMMAND
    head_sha = evidence["regenerated_head_sha"]
    named_check = evidence["named_check"]
    try:
        check_runs = _github_commit_check_runs(head_sha)
    except (urllib.error.URLError, TimeoutError, RuntimeError) as exc:
        pytest.skip(f"github check-runs API unavailable: {exc}")

    observed = _named_check_discovery_from_check_runs(
        check_runs, named_check=named_check, head_sha=head_sha
    )
    assert observed["name"] == discovery["name"] == named_check
    assert observed["state"] == discovery["state"] == evidence["check_conclusion"]
    assert observed["head_sha"] == discovery["head_sha"] == head_sha
    assert observed["check_run_id"] == discovery["check_run_id"] == evidence["check_run_id"]
    assert observed["link"] == discovery["link"]
    assert str(evidence["workflow_run_id"]) in observed["link"]


def test_issue_1657_pr_1649_sync_core_classification_record():
    """#1649 sync-core classification record stays aligned with the Evidence head."""
    require_checkout()
    evidence = _read_json_fixture(ISSUE_1657_PR_1649_CI_EVIDENCE)
    classification = _read_json_fixture(ISSUE_1657_PR_1649_SYNC_CORE_CLASSIFICATION)
    assert classification["sync_pr"] == evidence["sync_pr"] == 1649
    assert classification["target"] == "stranske/Orchestrator#1649"
    assert classification["evidence_head_sha"] == evidence["regenerated_head_sha"]
    if classification["acceptance_classification_complete"]:
        head = classification["classified_head_sha"]
        assert isinstance(head, str) and head
        assert head == evidence["regenerated_head_sha"]
        assert classification["pin_conflict_finding_cleared"] is True
        disposition = classification.get("disposition")
        assert isinstance(disposition, str) and disposition
        assert disposition not in {"pin-conflict", "pin-held", "repair-refresh-pending"}
    else:
        assert classification["classified_head_sha"] is None
        assert classification.get("blocker")


def _issue_1657_pr_1649_evidence_acceptance_invariants(evidence: dict[str, object]) -> None:
    """Fields that must hold when the recorded Evidence check clears acceptance A1."""
    passed = evidence.get("acceptance_evidence_check_passed")
    conclusion = evidence.get("check_conclusion")
    if passed:
        assert conclusion == "success"
        assert evidence.get("branch_regenerated_after_baseline_merge") is True
        discovery = evidence.get("gh_pr_checks_discovery")
        assert isinstance(discovery, dict)
        assert discovery.get("state") == "success"
        assert discovery.get("head_sha") == evidence.get("regenerated_head_sha")
        run_view = evidence.get("gh_run_view")
        assert isinstance(run_view, dict)
        assert run_view.get("conclusion") == "success"
        assert run_view.get("named_check_conclusion") == "success"
        assert run_view.get("head_sha") == evidence.get("regenerated_head_sha")
    elif conclusion == "success":
        raise AssertionError(
            "check_conclusion is success but acceptance_evidence_check_passed is false"
        )


def _issue_1657_pr_1649_acceptance_records_cross_invariants(
    evidence: dict[str, object],
    classification: dict[str, object],
) -> None:
    """End-state coupling between Evidence A1 and sync-core classification acceptance."""
    _issue_1657_pr_1649_evidence_acceptance_invariants(evidence)
    evidence_passed = evidence.get("acceptance_evidence_check_passed") is True
    classification_complete = classification.get("acceptance_classification_complete") is True
    if classification_complete:
        assert evidence_passed, "sync-core classification cannot complete before Evidence passes"
        head = classification.get("classified_head_sha")
        assert isinstance(head, str) and head
        assert head == evidence.get("regenerated_head_sha")
        round_id = classification.get("sync_core_round_id")
        assert isinstance(round_id, str) and round_id
        assert classification.get("pin_conflict_finding_cleared") is True


def test_issue_1657_pr_1649_acceptance_records_cross_consistency():
    """Issue #1657 acceptance A1 and sync-core classification records stay mutually consistent."""
    require_checkout()
    evidence = _read_json_fixture(ISSUE_1657_PR_1649_CI_EVIDENCE)
    classification = _read_json_fixture(ISSUE_1657_PR_1649_SYNC_CORE_CLASSIFICATION)
    _issue_1657_pr_1649_acceptance_records_cross_invariants(evidence, classification)


def test_issue_1657_pr_1649_acceptance_cross_invariants_completed_and_rejections():
    """Exercise completed-acceptance checks and reject mismatched or incomplete records."""
    head = "a" * 40
    completed_evidence: dict[str, object] = {
        "regenerated_head_sha": head,
        "branch_regenerated_after_baseline_merge": True,
        "check_conclusion": "success",
        "acceptance_evidence_check_passed": True,
        "gh_pr_checks_discovery": {"state": "success", "head_sha": head},
        "gh_run_view": {
            "conclusion": "success",
            "named_check_conclusion": "success",
            "head_sha": head,
        },
    }
    completed_classification: dict[str, object] = {
        "acceptance_classification_complete": True,
        "classified_head_sha": head,
        "sync_core_round_id": "sync-core-2026-12-09T17:00:00Z",
        "pin_conflict_finding_cleared": True,
    }
    _issue_1657_pr_1649_acceptance_records_cross_invariants(
        completed_evidence, completed_classification
    )

    with pytest.raises(AssertionError):
        _issue_1657_pr_1649_acceptance_records_cross_invariants(
            completed_evidence,
            {**completed_classification, "classified_head_sha": "b" * 40},
        )

    with pytest.raises(AssertionError):
        _issue_1657_pr_1649_acceptance_records_cross_invariants(
            completed_evidence,
            {**completed_classification, "sync_core_round_id": ""},
        )

    with pytest.raises(AssertionError):
        _issue_1657_pr_1649_acceptance_records_cross_invariants(
            completed_evidence,
            {**completed_classification, "pin_conflict_finding_cleared": False},
        )

    with pytest.raises(AssertionError, match="cannot complete before Evidence passes"):
        _issue_1657_pr_1649_acceptance_records_cross_invariants(
            {
                **completed_evidence,
                "acceptance_evidence_check_passed": False,
                "check_conclusion": "failure",
            },
            completed_classification,
        )

    with pytest.raises(AssertionError, match="acceptance_evidence_check_passed is false"):
        _issue_1657_pr_1649_acceptance_records_cross_invariants(
            {**completed_evidence, "acceptance_evidence_check_passed": False},
            {**completed_classification, "acceptance_classification_complete": False},
        )


def test_issue_1657_pytest_invocation_tail_quotes_spaced_interpreter_path():
    """Spaced Python interpreter paths stay a single shlex token in the gate command."""
    spaced = "/tmp/project copy/venv/bin/python3"
    command = _issue_1657_repo_gate_test_command(spaced)
    parts = shlex.split(command)
    assert parts[0] == spaced
    assert _pytest_invocation_tail(command) == _pytest_invocation_tail(
        ISSUE_1657_REPO_GATE_TEST_COMMAND
    )


def _issue_1657_pr_1649_derive_task_completion(
    evidence: dict[str, object],
    local_gate: dict[str, object],
    classification: dict[str, object],
) -> dict[str, bool]:
    """Derive PR task checkbox state from the three #1657 evidence fixtures."""
    replay = local_gate.get("subprocess_replay")
    replay_ok = isinstance(replay, dict)
    source_revisions = local_gate.get("source_revisions")
    revisions_ok = isinstance(source_revisions, dict) and bool(source_revisions)
    write_evidence = (
        evidence.get("branch_regenerated_after_baseline_merge") is True
        and isinstance(evidence.get("regenerated_head_sha"), str)
        and isinstance(evidence.get("gh_pr_checks_discovery"), dict)
        and isinstance(evidence.get("gh_run_view"), dict)
    )
    write_local = local_gate.get("repository_test_exit_code") == 0 and replay_ok
    classified_head = classification.get("classified_head_sha")
    round_id = classification.get("sync_core_round_id")
    disposition = classification.get("disposition")
    write_classification = (
        classification.get("evidence_head_sha") == evidence.get("regenerated_head_sha")
        and isinstance(classified_head, str)
        and bool(classified_head.strip())
        and classified_head == evidence.get("regenerated_head_sha")
        and isinstance(round_id, str)
        and bool(round_id.strip())
        and isinstance(disposition, str)
        and bool(disposition.strip())
    )
    deliberate_break = replay_ok and {"deliberate_break", "restored"}.issubset(replay.keys())
    evidence_passed = evidence.get("acceptance_evidence_check_passed") is True
    classification_complete = classification.get("acceptance_classification_complete") is True
    return {
        "write_evidence_run_record": write_evidence,
        "write_local_test_record": write_local,
        "write_sync_core_classification_record": write_classification,
        "verify_evidence_check_passed_on_recorded_head": evidence_passed,
        "verify_local_test_exit_zero": local_gate.get("repository_test_exit_code") == 0,
        "verify_deliberate_break_output_revisions": deliberate_break and revisions_ok,
        "verify_sync_core_classifies_without_finding": classification_complete,
        "acceptance_a1_evidence_check_passed": evidence_passed,
        "acceptance_a2_local_test_and_deliberate_break": write_local and deliberate_break,
        "acceptance_a3_sync_core_classification": classification_complete,
    }


def _issue_1657_pr_1649_markdown_checkbox_lines(section_text: str) -> list[bool]:
    """Return checked-state for each `- [ ]` / `- [x]` line in a markdown section."""
    states: list[bool] = []
    for line in section_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("- [x]"):
            states.append(True)
        elif stripped.startswith("- [ ]"):
            states.append(False)
    return states


def _issue_1657_pr_1649_markdown_section(body: str, heading: str) -> str:
    """Slice markdown from ``heading`` until the next ``###`` heading or EOF."""
    marker = heading.strip()
    start = body.find(marker)
    if start < 0:
        raise AssertionError(f"missing PR body section {marker!r}")
    tail = body[start + len(marker) :]
    end = tail.find("\n### ")
    return tail[:end] if end >= 0 else tail


def _issue_1657_pr_1649_pr_body_checkbox_complete(derived: dict[str, bool]) -> int:
    """Count PR-body checkboxes ticked across Tasks, Additional PR tasks, and Acceptance."""
    all_slots = (
        *_ISSUE_1657_TASKS_ORDER,
        *_ISSUE_1657_ADDITIONAL_PR_TASK_ORDER,
        *_ISSUE_1657_ACCEPTANCE_CHECKBOX_ORDER,
    )
    return sum(1 for task_id in all_slots if derived[task_id])


def test_issue_1657_pr_1649_pr_body_task_checkboxes_match_reconciliation():
    """Canonical PR-body checkbox markdown matches derived #1657 task reconciliation."""
    require_checkout()
    evidence = _read_json_fixture(ISSUE_1657_PR_1649_CI_EVIDENCE)
    local_gate = _read_json_fixture(ISSUE_1657_PR_1649_LOCAL_GATE)
    classification = _read_json_fixture(ISSUE_1657_PR_1649_SYNC_CORE_CLASSIFICATION)
    derived = _issue_1657_pr_1649_derive_task_completion(evidence, local_gate, classification)
    body = ISSUE_1657_PR_BODY_TASK_CHECKBOXES.read_text(encoding="utf-8")

    tasks_section = _issue_1657_pr_1649_markdown_section(body, "### Tasks")
    task_checks = _issue_1657_pr_1649_markdown_checkbox_lines(tasks_section)
    assert task_checks == [derived[task_id] for task_id in _ISSUE_1657_TASKS_ORDER]

    additional_section = _issue_1657_pr_1649_markdown_section(body, "### Additional PR tasks")
    additional_checks = _issue_1657_pr_1649_markdown_checkbox_lines(additional_section)
    expected_additional = [derived[task_id] for task_id in _ISSUE_1657_ADDITIONAL_PR_TASK_ORDER]
    assert additional_checks == expected_additional

    acceptance_section = _issue_1657_pr_1649_markdown_section(body, "### Acceptance Criteria")
    acceptance_checks = _issue_1657_pr_1649_markdown_checkbox_lines(acceptance_section)
    expected_acceptance = [derived[task_id] for task_id in _ISSUE_1657_ACCEPTANCE_CHECKBOX_ORDER]
    assert acceptance_checks == expected_acceptance

    checkbox_complete = _issue_1657_pr_1649_pr_body_checkbox_complete(derived)
    assert sum(task_checks) + sum(additional_checks) + sum(acceptance_checks) == checkbox_complete


def test_issue_1657_pr_1649_task_reconciliation_matches_fixtures():
    """PR task reconciliation fixture matches derived completion from evidence records."""
    require_checkout()
    evidence = _read_json_fixture(ISSUE_1657_PR_1649_CI_EVIDENCE)
    local_gate = _read_json_fixture(ISSUE_1657_PR_1649_LOCAL_GATE)
    classification = _read_json_fixture(ISSUE_1657_PR_1649_SYNC_CORE_CLASSIFICATION)
    reconciliation = _read_json_fixture(ISSUE_1657_PR_TASK_RECONCILIATION)
    derived = _issue_1657_pr_1649_derive_task_completion(evidence, local_gate, classification)
    recorded = reconciliation.get("tasks")
    assert isinstance(recorded, dict)
    assert set(recorded) == set(derived)
    assert recorded == derived
    checkbox_complete = _issue_1657_pr_1649_pr_body_checkbox_complete(derived)
    assert reconciliation.get("progress_complete") == checkbox_complete
    blocked = reconciliation.get("blocked_on_external_regeneration")
    assert isinstance(blocked, list)
    assert set(blocked) == {task_id for task_id, done in derived.items() if not done}
    all_slots = (
        *_ISSUE_1657_TASKS_ORDER,
        *_ISSUE_1657_ADDITIONAL_PR_TASK_ORDER,
        *_ISSUE_1657_ACCEPTANCE_CHECKBOX_ORDER,
    )
    total = reconciliation.get("progress_total")
    assert total == len(all_slots) == 14
    unchecked = sum(1 for task_id in all_slots if not derived[task_id])
    assert checkbox_complete + unchecked == total
    for task_id in blocked:
        assert derived[task_id] is False, task_id
    assert _issue_1657_pr_1649_pr_body_checkbox_complete({k: True for k in derived}) == total


def test_issue_1657_pr_1649_machine_readable_write_task_records():
    """Machine-readable mirrors exist for the three #1657 write-record PR tasks."""
    require_checkout()
    evidence = _read_json_fixture(ISSUE_1657_PR_1649_CI_EVIDENCE)
    local_gate = _read_json_fixture(ISSUE_1657_PR_1649_LOCAL_GATE)
    classification = _read_json_fixture(ISSUE_1657_PR_1649_SYNC_CORE_CLASSIFICATION)
    for record in (evidence, local_gate, classification):
        assert record["issue"] == 1657
        assert record["sync_pr"] == 1649
    assert local_gate["repository_test_exit_code"] == 0
    assert _pytest_invocation_tail(
        local_gate["repository_test_command"]
    ) == _pytest_invocation_tail(ISSUE_1657_REPO_GATE_TEST_COMMAND)
    assert classification["evidence_head_sha"] == evidence["regenerated_head_sha"]
    derived = _issue_1657_pr_1649_derive_task_completion(evidence, local_gate, classification)
    if evidence.get("branch_regenerated_after_baseline_merge") is True:
        assert derived["write_evidence_run_record"] is True
    else:
        assert derived["write_evidence_run_record"] is False
    assert derived["write_local_test_record"] is True
    if classification.get("classified_head_sha") is None:
        assert isinstance(classification.get("blocker"), str) and classification["blocker"].strip()
        assert derived["write_sync_core_classification_record"] is False
    else:
        assert derived["write_sync_core_classification_record"] is True

    populated = _issue_1657_pr_1649_derive_task_completion(
        evidence,
        local_gate,
        {
            **classification,
            "classified_head_sha": evidence["regenerated_head_sha"],
            "sync_core_round_id": "sync-core-2026-12-09T17:00:00Z",
            "disposition": "ready",
        },
    )
    assert populated["write_sync_core_classification_record"] is True

    head_only = _issue_1657_pr_1649_derive_task_completion(
        evidence,
        local_gate,
        {
            **classification,
            "classified_head_sha": evidence["regenerated_head_sha"],
            "sync_core_round_id": None,
            "disposition": "ready",
        },
    )
    assert head_only["write_sync_core_classification_record"] is False

    blank_disposition = _issue_1657_pr_1649_derive_task_completion(
        evidence,
        local_gate,
        {
            **classification,
            "classified_head_sha": evidence["regenerated_head_sha"],
            "sync_core_round_id": "sync-core-2026-12-09T17:00:00Z",
            "disposition": "   ",
        },
    )
    assert blank_disposition["write_sync_core_classification_record"] is False


def test_issue_1657_pr_1649_evidence_run_record_has_task_fields():
    """Evidence run record includes gh pr checks + gh run view head SHA and named check conclusion."""
    require_checkout()
    evidence = _read_json_fixture(ISSUE_1657_PR_1649_CI_EVIDENCE)
    head = evidence.get("regenerated_head_sha")
    assert isinstance(head, str) and len(head) == 40
    named = evidence.get("named_check")
    assert isinstance(named, str) and named
    conclusion = evidence.get("check_conclusion")
    assert isinstance(conclusion, str) and conclusion
    discovery = evidence.get("gh_pr_checks_discovery")
    assert isinstance(discovery, dict)
    assert discovery.get("located_with") == GH_PR_CHECKS_1649_COMMAND
    assert discovery.get("head_sha") == head
    assert discovery.get("name") == named
    assert discovery.get("state") == conclusion
    run_view = evidence.get("gh_run_view")
    assert isinstance(run_view, dict)
    assert run_view.get("located_with") == _gh_run_view_command(int(evidence["workflow_run_id"]))
    assert run_view.get("head_sha") == head
    assert run_view.get("named_check_conclusion") == conclusion
    assert isinstance(evidence.get("workflow_run_id"), int)
    assert isinstance(evidence.get("workflow_run_url"), str)


def test_issue_1657_pr_1649_open_evidence_record_has_blocker():
    """Pre-acceptance Evidence record documents maint regeneration and names the failing check."""
    require_checkout()
    evidence = _read_json_fixture(ISSUE_1657_PR_1649_CI_EVIDENCE)
    assert evidence.get("acceptance_evidence_check_passed") is False
    blocker = evidence.get("blocker")
    assert isinstance(blocker, str) and blocker.strip()
    assert evidence.get("branch_regenerated_after_baseline_merge") is False
    assert evidence.get("check_conclusion") == evidence["gh_pr_checks_discovery"]["state"]
    assert evidence["gh_run_view"]["located_with"] == _gh_run_view_command(
        int(evidence["workflow_run_id"])
    )
    assert evidence["gh_pr_checks_discovery"]["located_with"] == GH_PR_CHECKS_1649_COMMAND


def test_issue_1657_pr_1649_live_sync_pr_head_matches_evidence_record():
    """Live sync PR #1649 head matches the recorded Evidence SHA until fixtures are refreshed."""
    require_checkout()
    evidence = _read_json_fixture(ISSUE_1657_PR_1649_CI_EVIDENCE)
    recorded = evidence["regenerated_head_sha"]
    try:
        live_head = _github_pull_request_head(evidence["sync_pr"])
    except (urllib.error.URLError, TimeoutError, RuntimeError) as exc:
        pytest.skip(f"github pulls API unavailable: {exc}")
    assert live_head == recorded, (
        f"sync PR #{evidence['sync_pr']} head moved to {live_head}; "
        "refresh tests/fixtures/issue-1657-pr-1649-ci-evidence.json after regeneration"
    )


def test_issue_1657_pr_1649_local_gate_replay_record(tmp_path):
    """Local test record for the #1649 named gate matches a live repository test run."""
    require_checkout()
    require_git()
    record = _read_json_fixture(ISSUE_1657_PR_1649_LOCAL_GATE)
    assert _pytest_invocation_tail(record["repository_test_command"]) == _pytest_invocation_tail(
        ISSUE_1657_REPO_GATE_TEST_COMMAND
    )
    assert record["named_gate"] == "test_baseline_accepts_measured_sync_pr_1649_toolchain"
    assert record["repository_test_exit_code"] == 0

    replay_env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    result = subprocess.run(
        shlex.split(ISSUE_1657_REPO_GATE_TEST_COMMAND),
        cwd=HERE,
        env=replay_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    measurement = json.loads(ISSUE_1653_MEASUREMENT.read_text(encoding="utf-8"))
    pins = measurement["report"]["pins"]
    doc = BASELINE_DOC.read_text(encoding="utf-8")
    phases = _sync_pr_1649_gate_subprocess_phases(tmp_path, doc=doc, pins=pins)
    for phase, expected in record["subprocess_replay"].items():
        observed = phases[phase]
        assert observed["exit_code"] == expected["exit_code"], phase
        assert observed["output_revision"] == expected["output_revision"], phase
        assert observed["markers"] == tuple(expected["markers"]), phase
        if "break" in expected:
            assert observed.get("break") == expected["break"], phase

    for path_text, blob_sha in record["source_revisions"].items():
        assert _git_blob_sha(HERE / path_text) == blob_sha, path_text


def test_issue_1657_pr_1649_deliberate_break_record(tmp_path):
    """Deliberate-break record: named gate fails on stale marker, restores with output revisions."""
    require_checkout()
    require_git()
    record = _read_json_fixture(ISSUE_1657_PR_1649_LOCAL_GATE)
    named_gate = record["named_gate"]
    assert named_gate == "test_baseline_accepts_measured_sync_pr_1649_toolchain"

    measurement = json.loads(ISSUE_1653_MEASUREMENT.read_text(encoding="utf-8"))
    pins = measurement["report"]["pins"]
    doc = BASELINE_DOC.read_text(encoding="utf-8")
    phases = _sync_pr_1649_gate_subprocess_phases(tmp_path, doc=doc, pins=pins)

    for phase_name in ("deliberate_break", "restored"):
        expected = record["subprocess_replay"][phase_name]
        observed = phases[phase_name]
        assert observed["exit_code"] == expected["exit_code"], phase_name
        assert observed["output_revision"] == expected["output_revision"], phase_name
        assert observed["markers"] == tuple(expected["markers"]), phase_name

    break_meta = record["subprocess_replay"]["deliberate_break"]
    assert phases["deliberate_break"]["break"] == break_meta["break"]
    assert break_meta["exit_code"] == 1
    assert "BLACK_VERSION pinned 26.12.0, measured 26.10.1" in break_meta["markers"]
    assert record["subprocess_replay"]["restored"]["exit_code"] == 0

    for path_text, blob_sha in record["source_revisions"].items():
        assert _git_blob_sha(HERE / path_text) == blob_sha, path_text


def test_sync_pr_1649_black_pin_requires_issue_1653_measurement():
    """Black 26.12.0 in sync PR #1649 must have a complete nine-tool baseline marker."""
    pins = proposed_pins_from_issue_1653_measurement()
    stale = (
        "<!-- measured-with: black=26.10.1 ruff=0.17.6 isort=9.0.2 docformatter=1.7.8 "
        "mypy=2.4.1 pytest=9.2.0 pytest-cov=7.1.0 pytest-xdist=3.8.0 coverage=7.18.0 -->"
    )
    message = _baseline_mismatch(stale, pins)
    assert message is not None
    assert "BLACK_VERSION pinned 26.12.0, measured 26.10.1" in message

    doc = BASELINE_DOC.read_text(encoding="utf-8")
    assert _baseline_mismatch(doc, pins) is None


def test_baseline_diagnostic_names_the_bumped_and_the_missing_pin():
    """Name bumped and absent pins with both versions, without dumping the full pin dictionary."""
    pins = {f"{tool.upper().replace('-', '_')}_VERSION": "2.0.0" for tool in _NINE_TOOLS}
    doc = "<!-- measured-with: " + " ".join(f"{t}=2.0.0" for t in _NINE_TOOLS) + " -->"
    assert _baseline_mismatch(doc, pins) is None

    bumped = {**pins, "RUFF_VERSION": "2.0.1"}
    message = _baseline_mismatch(doc, bumped)
    assert message is not None
    assert "RUFF_VERSION pinned 2.0.1, measured 2.0.0" in message
    assert "All pins:" not in message
    assert message.endswith("retain its measurements.")
    for key in pins.keys() - {"RUFF_VERSION"}:
        assert key not in message

    missing = {k: v for k, v in pins.items() if k != "COVERAGE_VERSION"}
    missing["RUFF_VERSION"] = "2.0.1"
    message = _baseline_mismatch(doc, missing)
    assert message is not None
    assert "RUFF_VERSION pinned 2.0.1, measured 2.0.0" in message
    assert "COVERAGE_VERSION pinned missing, measured 2.0.0" in message
    assert "All pins:" not in message
    assert message.endswith("retain its measurements.")
    for key in missing.keys() - {"RUFF_VERSION"}:
        assert key not in message

    incomplete = doc.replace(" coverage=2.0.0", "")
    message = _baseline_mismatch(incomplete, pins)
    assert message is not None
    assert "no complete nine-tool measurement exists" in message
    assert "All pins:" not in message
    assert message.endswith("retain its measurements.")
    for key in pins:
        assert key not in message


def test_baseline_accepts_measured_sync_pr_1403_toolchain(tmp_path):
    """Replay the full Gate config with pending pins, then break and restore each stale pin."""
    require_checkout()
    record = BASELINE_DOC.parent / "evidence" / "issue-1404" / "measurement.json"
    measurement = json.loads(record.read_text(encoding="utf-8"))
    report = measurement["report"]
    pins = report["pins"]
    # A matching marker alone cannot prove that the proposed bundle was installed.
    # Bind the replay to the strict collector's observed versions for all nine tools.
    expected_versions = {
        tool: pins[f"{tool.upper().replace('-', '_')}_VERSION"] for tool in _NINE_TOOLS
    }
    assert report["installed_versions"] == expected_versions
    assert report["problems"] == []
    # Versions alone cannot establish that the measured checks actually passed.
    # Require every check and its captured command result before replaying the bundle.
    checks = {check["check"]: check for check in report["checks"]}
    assert set(checks) == {"lint-ruff", "lint-format", "typecheck-mypy", "coverage"}
    for check in checks.values():
        assert check["blocking"] == 0, check
        assert check["drainable"] == 0, check
    commands = measurement["commands"]
    assert commands
    for command in commands:
        assert command["exit_code"] == 0, command
    # A successful version probe cannot stand in for an omitted measured check.
    executed_commands = {" ".join(command["command"]) for command in commands}
    for name in ("lint-ruff", "lint-format", "typecheck-mypy"):
        assert checks[name]["command"] in executed_commands, checks[name]
    coverage_probe = {"--cov", "--cov-config=pyproject.toml", "--collect-only"}

    def is_pytest_coverage_probe(command):
        return command["command"][1:3] == ["-m", "pytest"] and coverage_probe <= set(
            command["command"]
        )

    assert any(
        is_pytest_coverage_probe(command) for command in commands
    ), "the measurement must retain the pytest coverage-startup command"
    doc = BASELINE_DOC.read_text(encoding="utf-8")

    # Replay the proposed payload through the real file reader without editing the live pins.
    pin_file = tmp_path / "autofix-versions.env"
    baseline_doc = tmp_path / "CI_LINT_BASELINE.md"
    pin_file.write_text(
        "\n".join(f"{key}={value}" for key, value in pins.items()) + "\n", encoding="utf-8"
    )
    baseline_doc.write_text(doc, encoding="utf-8")
    plugin = tmp_path / "pending_baseline.py"
    plugin.write_text(
        "from pathlib import Path\n"
        "import test_ci_gate_config as gate\n\n"
        "gate.PINS = Path(__file__).with_name('autofix-versions.env')\n"
        "gate.BASELINE_DOC = Path(__file__).with_name('CI_LINT_BASELINE.md')\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            str(path) for path in (tmp_path, HERE / "src", HERE, HERE / "tests")
        ),
        "PYTEST_ADDOPTS": "",
    }

    def run_gate(*, whole_config=False):
        # The proposed bundle must satisfy all configuration checks as well as the baseline.
        # Exclude this subprocess-driving test so the full-file replay cannot recurse.
        target = (
            ["-k", _SUBPROCESS_WHOLE_CONFIG_EXCLUDE, __file__]
            if whole_config
            else [f"{__file__}::test_baseline_was_measured_with_the_pinned_versions"]
        )
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-v",
                "-m",
                "not slow",
                "-p",
                "pending_baseline",
                *target,
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    result = run_gate(whole_config=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "test_baseline_was_measured_with_the_pinned_versions PASSED" in result.stdout
    assert "test_pin_file_exists_and_pins_exactly PASSED" in result.stdout
    assert "deselected" in result.stdout

    # Break tests age markers in the #1403 bundle only. A newer complete marker (#1578) would
    # otherwise become the closest mismatch and change the expected diagnostic.
    doc_for_stale_break = re.sub(
        r"## Measured pending dev-tool PR #1578 toolchain[^\n]*\n\n.*?(?=\n## Measured pending dev-tool PR #1403)",
        "",
        doc,
        count=1,
        flags=re.S,
    )
    stale_versions = {"ruff": ("0.17.5", "0.17.4"), "coverage": ("7.17.3", "7.17.2")}
    for tools in (("ruff",), ("coverage",), ("ruff", "coverage")):
        stale = doc_for_stale_break
        expected_pins = set()
        for tool in tools:
            proposed, previous = stale_versions[tool]
            key = f"{tool.upper()}_VERSION"
            assert pins[key] == proposed
            assert f"{tool}={proposed}" in doc
            expected_pins.add(key)
            stale = stale.replace(f"{tool}={proposed}", f"{tool}={previous}")
        baseline_doc.write_text(stale, encoding="utf-8")
        result = run_gate()
        assert result.returncode == 1, result.stdout + result.stderr
        assert "test_baseline_was_measured_with_the_pinned_versions FAILED" in result.stdout
        assert "1 failed" in result.stdout
        # Check the diagnostic itself, and verify the real pytest failure emitted it.
        message = _baseline_mismatch(stale, pins)
        assert message is not None
        assert message in result.stdout
        for tool in tools:
            proposed, previous = stale_versions[tool]
            assert f"{tool.upper()}_VERSION pinned {proposed}, measured {previous}" in message
        assert "All pins:" not in message
        assert message.endswith("retain its measurements.")
        for key in pins.keys() - expected_pins:
            assert key not in message

        baseline_doc.write_text(doc, encoding="utf-8")
        result = run_gate()
        assert result.returncode == 0, result.stdout + result.stderr
        assert "1 passed" in result.stdout


def test_baseline_accepts_measured_sync_pr_1578_toolchain(tmp_path):
    """Replay sync PR #1578 pins against the recorded baseline; break stale markers."""
    require_checkout()
    record = HERE / "docs" / "evidence" / "issue-1623" / "measurement.json"
    measurement = json.loads(record.read_text(encoding="utf-8"))
    report = measurement["report"]
    pins = report["pins"]
    expected_versions = {
        tool: pins[f"{tool.upper().replace('-', '_')}_VERSION"] for tool in _NINE_TOOLS
    }
    assert report["installed_versions"] == expected_versions
    assert report["problems"] == []
    checks = {check["check"]: check for check in report["checks"]}
    assert set(checks) == {"lint-ruff", "lint-format", "typecheck-mypy", "coverage"}
    for check in checks.values():
        assert check["blocking"] == 0, check
        assert check["drainable"] == 0, check
    commands = measurement["commands"]
    assert commands
    for command in commands:
        assert command["exit_code"] == 0, command
    executed_commands = {" ".join(command["command"]) for command in commands}
    for name in ("lint-ruff", "lint-format", "typecheck-mypy"):
        assert checks[name]["command"] in executed_commands, checks[name]
    coverage_probe = {"--cov", "--cov-config=pyproject.toml", "--collect-only"}

    def is_pytest_coverage_probe(command):
        return command["command"][1:3] == ["-m", "pytest"] and coverage_probe <= set(
            command["command"]
        )

    assert any(
        is_pytest_coverage_probe(command) for command in commands
    ), "the measurement must retain the pytest coverage-startup command"
    doc = BASELINE_DOC.read_text(encoding="utf-8")

    pin_file = tmp_path / "autofix-versions.env"
    baseline_doc = tmp_path / "CI_LINT_BASELINE.md"
    pin_file.write_text(
        "\n".join(f"{key}={value}" for key, value in pins.items()) + "\n", encoding="utf-8"
    )
    baseline_doc.write_text(doc, encoding="utf-8")
    plugin = tmp_path / "pending_baseline.py"
    plugin.write_text(
        "from pathlib import Path\n"
        "import test_ci_gate_config as gate\n\n"
        "gate.PINS = Path(__file__).with_name('autofix-versions.env')\n"
        "gate.BASELINE_DOC = Path(__file__).with_name('CI_LINT_BASELINE.md')\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            str(path) for path in (tmp_path, HERE / "src", HERE, HERE / "tests")
        ),
        "PYTEST_ADDOPTS": "",
    }

    def run_gate(*, whole_config=False):
        target = (
            ["-k", _SUBPROCESS_WHOLE_CONFIG_EXCLUDE, __file__]
            if whole_config
            else [f"{__file__}::test_baseline_was_measured_with_the_pinned_versions"]
        )
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-v",
                "-m",
                "not slow",
                "-p",
                "pending_baseline",
                *target,
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    result = run_gate(whole_config=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "test_baseline_was_measured_with_the_pinned_versions PASSED" in result.stdout
    assert "test_pin_file_exists_and_pins_exactly PASSED" in result.stdout
    assert "deselected" in result.stdout

    stale_versions = {"ruff": ("0.17.6", "0.17.5"), "coverage": ("7.18.0", "7.17.3")}
    for tools in (("ruff",), ("coverage",), ("ruff", "coverage")):
        stale = doc
        expected_pins = set()
        for tool in tools:
            proposed, previous = stale_versions[tool]
            key = f"{tool.upper()}_VERSION"
            assert pins[key] == proposed
            assert f"{tool}={proposed}" in doc
            expected_pins.add(key)
            stale = stale.replace(f"{tool}={proposed}", f"{tool}={previous}")
        baseline_doc.write_text(stale, encoding="utf-8")
        result = run_gate()
        assert result.returncode == 1, result.stdout + result.stderr
        assert "test_baseline_was_measured_with_the_pinned_versions FAILED" in result.stdout
        assert "1 failed" in result.stdout
        message = _baseline_mismatch(stale, pins)
        assert message is not None
        assert message in result.stdout
        for tool in tools:
            proposed, previous = stale_versions[tool]
            assert f"{tool.upper()}_VERSION pinned {proposed}, measured {previous}" in message
        assert "All pins:" not in message
        assert message.endswith("retain its measurements.")
        for key in pins.keys() - expected_pins:
            assert key not in message

        baseline_doc.write_text(doc, encoding="utf-8")
        result = run_gate()
        assert result.returncode == 0, result.stdout + result.stderr
        assert "1 passed" in result.stdout


@pytest.mark.parametrize("complete_measurement", [True, False])
def test_baseline_diagnostic_omits_unmeasured_extra_pins(complete_measurement):
    """Unrelated pin names and values stay out of both mismatch and missing-baseline messages."""
    pins = {f"{tool.upper().replace('-', '_')}_VERSION": "2.0.0" for tool in _NINE_TOOLS}
    pins["UNRELATED_VERSION"] = "987.654.321"
    doc = "<!-- measured-with: " + " ".join(f"{t}=2.0.0" for t in _NINE_TOOLS) + " -->"
    assert _baseline_mismatch(doc, pins) is None
    pins["RUFF_VERSION"] = "2.0.1"
    if not complete_measurement:
        doc = ""

    message = _baseline_mismatch(doc, pins)

    assert message is not None
    assert "UNRELATED_VERSION" not in message
    assert "987.654.321" not in message
    assert "All pins:" not in message
    assert message.endswith("retain its measurements.")
    if complete_measurement:
        assert "RUFF_VERSION pinned 2.0.1, measured 2.0.0" in message
    else:
        assert "no complete nine-tool measurement exists" in message


@pytest.mark.parametrize("closest_first", [True, False])
def test_baseline_diagnostic_selects_closest_complete_measurement(closest_first):
    """With no exact match, the diagnostic reports the complete marker with fewest mismatches."""
    pins = {f"{tool.upper().replace('-', '_')}_VERSION": "2.0.0" for tool in _NINE_TOOLS}
    closest = " ".join(f"{t}={'1.0.0' if t == 'ruff' else '2.0.0'}" for t in _NINE_TOOLS)
    distant = " ".join(f"{t}={'1.0.0' if t in ('ruff', 'black') else '2.0.0'}" for t in _NINE_TOOLS)
    markers = [closest, distant]
    if not closest_first:
        markers.reverse()
    doc = "".join(f"<!-- measured-with: {m} -->" for m in markers)
    message = _baseline_mismatch(doc, pins)
    assert message is not None
    assert (
        "Unmeasured pins against the closest measurement: "
        "RUFF_VERSION pinned 2.0.0, measured 1.0.0." in message
    )
    assert "BLACK_VERSION" not in message


@pytest.mark.parametrize("defect", ["unknown-version", "hybrid", "incomplete"])
def test_baseline_requires_one_complete_matching_toolchain(defect, tmp_path, monkeypatch):
    """Exercise the named gate and its diagnostic through real fixture files."""
    tools = _NINE_TOOLS
    pins = {f"{tool.upper().replace('-', '_')}_VERSION": "2.0.0" for tool in tools}
    complete = " ".join(f"{tool}=2.0.0" for tool in tools)
    pin_file = tmp_path / "autofix-versions.env"
    baseline_doc = tmp_path / "CI_LINT_BASELINE.md"
    monkeypatch.setitem(globals(), "PINS", pin_file)
    monkeypatch.setitem(globals(), "BASELINE_DOC", baseline_doc)

    def write_pins(values):
        pin_file.write_text(
            "\n".join(f"{key}={value}" for key, value in values.items()) + "\n", encoding="utf-8"
        )

    for tool in tools:
        write_pins(pins)
        baseline_doc.write_text(f"<!-- measured-with: {complete} -->", encoding="utf-8")
        test_baseline_was_measured_with_the_pinned_versions()

        wrong = complete.replace(f"{tool}=2.0.0", f"{tool}=1.0.0")
        markers = {
            "unknown-version": complete,
            "hybrid": wrong + " -->\n<!-- measured-with: " + f"{tool}=2.0.0",
            "incomplete": complete.replace(f"{tool}=2.0.0", ""),
        }
        if defect == "unknown-version":
            bumped = dict(pins)
            bumped[f"{tool.upper().replace('-', '_')}_VERSION"] = "3.0.0"
            write_pins(bumped)
        baseline_doc.write_text(f"<!-- measured-with: {markers[defect]} -->", encoding="utf-8")
        with pytest.raises(AssertionError) as failure:
            test_baseline_was_measured_with_the_pinned_versions()
        assert str(failure.value).startswith(
            "CI_LINT_BASELINE.md has no complete measured toolchain matching "
            "autofix-versions.env. Unmeasured pins against the closest measurement:"
        )

        write_pins(pins)
        baseline_doc.write_text(f"<!-- measured-with: {complete} -->", encoding="utf-8")
        test_baseline_was_measured_with_the_pinned_versions()


def test_mypy_config_silences_nothing_by_error_code():
    """An OFF check is honest. A green check that examines nothing is not. But SCOPE is not SILENCE.

    THE DISTINCTION THIS TEST NOW DRAWS, because the old version forbade both and the difference is
    the whole design:

      * `disable_error_code` / `follow_imports = skip` make the check blind to a CLASS of error
        across every module, permanently, with nothing to count and no mechanism that removes it.
        Fifteen codes would have covered 603 of 608 findings. Still forbidden.
      * per-module `ignore_errors` names the modules that are not clean yet. Every finding stays
        discoverable (`scripts/ci_lint_baseline.py`), deleting a name restores that module's errors
        immediately, and `.verify-floor.json`'s `mypy_exempt_max` FAILS if the list grows. That is
        scoping with a drain and a bound, which is what let `typecheck` go from OFF over everything
        to ON over the clean 35.

    So the list is permitted and its BOUND is asserted — because an exempt list nobody counts is
    the same amnesty by a different route.

    Parsed from the TOML, never grepped from the text: the previous version substring-matched the
    file and tripped on a COMMENT explaining why `disable_error_code` was rejected. A check that
    fails on prose about itself teaches people to weaken it.
    """
    require_checkout()
    assert PYPROJECT.is_file(), (
        "pyproject.toml is missing. Without its [tool.mypy] section `mypy` aborts on 'Source "
        "file found twice under different module names' and the recorded count becomes "
        "unverifiable prose."
    )
    import tomllib

    with PYPROJECT.open("rb") as fh:
        mypy_cfg = tomllib.load(fh).get("tool", {}).get("mypy", {})
    sections = [mypy_cfg] + list(mypy_cfg.get("overrides") or [])
    for section in sections:
        for forbidden in ("disable_error_code", "follow_imports"):
            assert forbidden not in section, (
                f"the mypy config sets `{forbidden}`, which makes the check blind to a CLASS of "
                "error across modules — nothing to count, and no mechanism that removes it. "
                "Fifteen disabled codes would cover 603 of the 608 findings and make "
                "typecheck-mypy green while checking nothing, the exact defect verify.py exists to "
                "stop. Scope by MODULE with a counted, ceilinged list instead."
            )
    # Top-level `ignore_errors` would exempt everything at once, which has no drain either.
    assert "ignore_errors" not in mypy_cfg, (
        "[tool.mypy] sets a top-level `ignore_errors`, which exempts every module in one keyword. "
        "Use a per-module override list, which can be counted and bounded."
    )
    exempt = [
        m
        for o in (mypy_cfg.get("overrides") or [])
        if o.get("ignore_errors")
        for m in (o.get("module") if isinstance(o.get("module"), list) else [o.get("module")])
    ]
    if exempt:
        floor = json.loads((HERE / ".verify-floor.json").read_text(encoding="utf-8"))
        limit = floor.get("mypy_exempt_max")
        assert limit is not None, (
            f"{len(exempt)} module(s) are exempt from mypy but `.verify-floor.json` records no "
            "`mypy_exempt_max`. An exemption list nobody counts can only grow — that is an amnesty, "
            "not a ratchet. Record the bound."
        )
        assert len(exempt) <= int(limit), (
            f"{len(exempt)} modules are exempt from mypy but the agreed maximum is {limit}. The "
            "list may only ever shrink: type a module and delete its line, or raise the ceiling "
            "deliberately and say which module and why."
        )


@pytest.mark.parametrize("name", ["setup.cfg", "setup.py"])
def test_no_filename_triggered_packaging_file_appears(name):
    """`setup.cfg` / `setup.py` still trigger the editable install BY FILENAME, so they stay out.

    `reusable-10-ci-python.yml` appends `-e '.[app,dev]'` to its install when it sees either of
    these, with no metadata check — unlike pyproject.toml, which stranske/Workflows#3202 made
    metadata-based. This repo has ~99 flat modules and no build backend, so that install fails and
    both runtime jobs go red before a single test runs.
    """
    require_checkout()
    assert not (HERE / name).is_file(), (
        f"{name} exists at the repo root. reusable-10-ci-python.yml appends `-e '.[app,dev]'` to "
        f"its install on the mere PRESENCE of {name} — no metadata check, unlike pyproject.toml. "
        "With no build backend the tests job fails for both runtimes. Either make this a real "
        "installable package with `app` and `dev` extras, or keep tool configuration in "
        "pyproject.toml, which is metadata-gated."
    )


def test_pyproject_carries_tool_config_only_and_not_a_distribution():
    """THE DELIBERATE RELAXATION this file's previous expectation asked for, and its replacement.

    Until stranske/Workflows#3202 the Gate appended `-e '.[app,dev]'` on the mere existence of a
    pyproject.toml, so this repo could not have one at all and the Ruff/mypy settings lived in
    `ruff.toml` + `mypy.ini`. #3202 made that gate metadata-based via
    `pyproject_declares_distribution()`, and the old expectation here explicitly invited relaxing
    it for the tool-config-only case — "but make it deliberately". This is that change.

    What still has to hold, and why it is asserted rather than trusted: the moment this file grows
    `[project]`, `[build-system]` or `[tool.poetry]`, the Gate WILL try to install the repo. That
    is correct for a real package and fatal for ~99 flat modules with no backend, so the boundary
    gets a test rather than a comment. Adding a genuine package is fine — declare the backend and
    the `app`/`dev` extras, verify the install, and then change this test on purpose.
    """
    require_checkout()
    assert PYPROJECT.is_file(), "pyproject.toml is where the pytest, coverage and mypy config lives"
    import tomllib

    with PYPROJECT.open("rb") as fh:
        data = tomllib.load(fh)
    declares = sorted(k for k in ("project", "build-system") if k in data)
    if "poetry" in data.get("tool", {}):
        declares.append("tool.poetry")
    assert not declares, (
        f"pyproject.toml now declares {declares}, which makes `pyproject_declares_distribution()` "
        "true upstream and adds `-e '.[app,dev]'` to the install on all five Python jobs. This "
        "repo has ~99 flat modules under src/ and no build backend, so that install fails and the "
        "jobs go red before any test runs. If a real package is intended, add the backend and the "
        "app/dev extras, prove `pip install -e '.[app,dev]'` succeeds, and update this test."
    )
    # And the tool sections that had to move here must actually BE here — a pyproject.toml that
    # exists but omits them silently overrides .coveragerc / mypy.ini with nothing.
    for section in ("pytest", "coverage", "mypy"):
        assert section in data.get("tool", {}), (
            f"[tool.{section}] is missing. CI passes --cov-config/--config-file pointing at THIS "
            f"file whenever it exists, so an absent section is not a default — it is a silently "
            f"dropped setting."
        )


def test_every_cited_repo_path_resolves():
    """A pointer to a file that is not there is worse than no pointer: it reads as verified."""
    require_checkout()
    dangling = []
    for path in CITING_FILES:
        if not path.is_file():
            continue
        for start, block in comment_paragraphs(path.read_text(encoding="utf-8")):
            if UPSTREAM_REPO in block:
                continue
            for cited in CITED_REPO_PATH.findall(block):
                if not (HERE / cited).is_file():
                    dangling.append(f"{path.name} paragraph at line {start} cites {cited}")
    assert not dangling, (
        "these citations name files that do not exist in this checkout:\n  "
        + "\n  ".join(dangling)
        + f"\n\nFix the path, or name `{UPSTREAM_REPO}` in the same paragraph if it genuinely "
        "refers to that repo's tree. The pin file shipped citing `docs/ci/LINT_BASELINE.md` when "
        "the real path was `docs/CI_LINT_BASELINE.md`, so the one comment telling a reader where "
        "to re-measure before bumping a pin pointed at nothing."
    )
