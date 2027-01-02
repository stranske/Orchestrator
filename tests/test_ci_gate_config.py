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

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from scripts import ci_lint_baseline

import env_prereq

# Repo-root files, resolved through the shared rule rather than a local `parent.parent`:
# these tests live in `tests/` while the things they assert on live at the checkout root.
import paths

HERE = paths.REPO_ROOT
CI_WORKFLOW = HERE / ".github" / "workflows" / "ci.yml"
GATE = HERE / ".github" / "workflows" / "pr-00-gate.yml"
PINS = HERE / ".github" / "workflows" / "autofix-versions.env"
RUFF_TOML = HERE / "ruff.toml"
PYPROJECT = HERE / "pyproject.toml"  # mypy config moved here; CI reads only this when it exists
BASELINE_DOC = HERE / "docs" / "CI_LINT_BASELINE.md"
BASELINE_SCRIPT = HERE / "scripts" / "ci_lint_baseline.py"
BASELINE_REPORT_ENV = "CI_LINT_BASELINE_REPORT"
PAST_UPDATE_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "ci_lint_baseline"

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


def _baseline_report_path() -> Path | None:
    raw = os.environ.get(BASELINE_REPORT_ENV, "").strip()
    return Path(raw) if raw else None


def _baseline_report_mismatch(report_path: Path, pins: dict[str, str]) -> str | None:
    """Validate a CI-measured JSON baseline report against the pinned versions."""
    if not report_path.is_file():
        return f"{BASELINE_REPORT_ENV} points to missing baseline report: {report_path}"
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return f"could not parse baseline report {report_path}: {exc}"
    return ci_lint_baseline.report_mismatch(report, pins)


def _past_update_fixtures() -> list[Path]:
    fixtures = sorted(PAST_UPDATE_FIXTURES_DIR.glob("*.json"))
    assert fixtures, f"no past-update fixtures found in {PAST_UPDATE_FIXTURES_DIR}"
    return fixtures


def test_baseline_was_measured_with_the_pinned_versions():
    """The counts are version-specific, so a pin bump without a re-measure must go red."""
    require_checkout()
    pins = read_pins()
    report_path = _baseline_report_path()
    if (
        report_path is None
        and os.environ.get("GITHUB_WORKFLOW") == "Gate"
        and PINS == HERE / ".github" / "workflows" / "autofix-versions.env"
    ):
        pytest.skip("baseline report is measured and enforced by CI (ci.yml)")
    if report_path is not None:
        mismatch = _baseline_report_mismatch(report_path, pins)
    else:
        doc = BASELINE_DOC.read_text(encoding="utf-8")
        mismatch = _baseline_mismatch(doc, pins)
    assert mismatch is None, mismatch


def test_version_update_with_clean_report_needs_no_recorded_baseline(tmp_path, monkeypatch):
    """A changed pin file passes with a clean matching CI report even before the doc is updated."""
    require_checkout()
    changed_pins = {
        f"{tool.upper().replace('-', '_')}_VERSION": "9.9.9" if tool == "ruff" else "2.0.0"
        for tool in _NINE_TOOLS
    }
    pin_file = tmp_path / "autofix-versions.env"
    pin_file.write_text(
        "\n".join(f"{key}={value}" for key, value in changed_pins.items()) + "\n",
        encoding="utf-8",
    )
    stale_doc = tmp_path / "CI_LINT_BASELINE.md"
    stale_doc.write_text(
        "<!-- measured-with: " + " ".join(f"{t}=1.0.0" for t in _NINE_TOOLS) + " -->\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "PINS", pin_file)
    monkeypatch.setattr(sys.modules[__name__], "BASELINE_DOC", stale_doc)
    monkeypatch.delenv(BASELINE_REPORT_ENV, raising=False)

    # Without a report, the unrecorded version bump must still fail against the document.
    with pytest.raises(AssertionError, match="RUFF_VERSION pinned 9.9.9, measured 1.0.0"):
        test_baseline_was_measured_with_the_pinned_versions()

    report_file = tmp_path / "ci-lint-baseline.json"
    report_file.write_text(
        json.dumps(
            {
                "pins": changed_pins,
                "installed_versions": {
                    tool: changed_pins[f"{tool.upper().replace('-', '_')}_VERSION"]
                    for tool in _NINE_TOOLS
                },
                "checks": [],
                "problems": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(BASELINE_REPORT_ENV, str(report_file))

    test_baseline_was_measured_with_the_pinned_versions()


def test_version_update_with_problem_report_fails(tmp_path, monkeypatch):
    """A baseline report with any problem or mismatched pins must fail the gate check."""
    require_checkout()
    changed_pins = {
        f"{tool.upper().replace('-', '_')}_VERSION": "9.9.9" if tool == "ruff" else "2.0.0"
        for tool in _NINE_TOOLS
    }
    pin_file = tmp_path / "autofix-versions.env"
    pin_file.write_text(
        "\n".join(f"{key}={value}" for key, value in changed_pins.items()) + "\n",
        encoding="utf-8",
    )
    stale_doc = tmp_path / "CI_LINT_BASELINE.md"
    stale_doc.write_text(
        "<!-- measured-with: " + " ".join(f"{t}=1.0.0" for t in _NINE_TOOLS) + " -->\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "PINS", pin_file)
    monkeypatch.setattr(sys.modules[__name__], "BASELINE_DOC", stale_doc)

    # 1. Non-empty problems list must fail even when pins match.
    problem_report = tmp_path / "problem-report.json"
    problem_report.write_text(
        json.dumps(
            {
                "pins": changed_pins,
                "installed_versions": {
                    tool: changed_pins[f"{tool.upper().replace('-', '_')}_VERSION"]
                    for tool in _NINE_TOOLS
                },
                "checks": [],
                "problems": ["ruff 0.17.8 installed but 9.9.9 pinned"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(BASELINE_REPORT_ENV, str(problem_report))
    with pytest.raises(AssertionError, match="problem"):
        test_baseline_was_measured_with_the_pinned_versions()

    # 2. Differing pins in report must fail even when problems list is empty.
    mismatched_pins = {**changed_pins, "RUFF_VERSION": "0.17.8"}
    mismatched_report = tmp_path / "mismatched-report.json"
    mismatched_report.write_text(
        json.dumps(
            {
                "pins": mismatched_pins,
                "installed_versions": {
                    tool: mismatched_pins[f"{tool.upper().replace('-', '_')}_VERSION"]
                    for tool in _NINE_TOOLS
                },
                "checks": [],
                "problems": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(BASELINE_REPORT_ENV, str(mismatched_report))
    with pytest.raises(AssertionError, match="RUFF_VERSION pinned 9.9.9, reported 0.17.8"):
        test_baseline_was_measured_with_the_pinned_versions()

    # 3. Missing report file must fail loudly rather than falling back silently.
    monkeypatch.setenv(BASELINE_REPORT_ENV, str(tmp_path / "missing-report.json"))
    with pytest.raises(AssertionError, match="missing baseline report"):
        test_baseline_was_measured_with_the_pinned_versions()


def test_baseline_skips_only_live_check_in_gate_workflow(tmp_path, monkeypatch):
    """Gate skips only the live pin check without a report; CI, local, and unit tests enforce."""
    require_checkout()
    stale_doc = tmp_path / "CI_LINT_BASELINE.md"
    stale_doc.write_text(
        "<!-- measured-with: " + " ".join(f"{t}=0.0.0" for t in _NINE_TOOLS) + " -->\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "BASELINE_DOC", stale_doc)
    monkeypatch.delenv(BASELINE_REPORT_ENV, raising=False)

    # Live PINS in Gate without CI_LINT_BASELINE_REPORT skips even when the recorded doc is stale.
    monkeypatch.setenv("GITHUB_WORKFLOW", "Gate")
    with pytest.raises(pytest.skip.Exception, match=r"CI \(ci\.yml\)"):
        test_baseline_was_measured_with_the_pinned_versions()

    # CI (ci.yml) and local runs never skip and still enforce the mismatch.
    monkeypatch.setenv("GITHUB_WORKFLOW", "CI")
    with pytest.raises(AssertionError, match="Unmeasured pins"):
        test_baseline_was_measured_with_the_pinned_versions()

    monkeypatch.delenv("GITHUB_WORKFLOW", raising=False)
    with pytest.raises(AssertionError, match="Unmeasured pins"):
        test_baseline_was_measured_with_the_pinned_versions()

    # In Gate, providing a report still enforces validation rather than skipping.
    monkeypatch.setenv("GITHUB_WORKFLOW", "Gate")
    monkeypatch.setenv(BASELINE_REPORT_ENV, str(tmp_path / "missing-report.json"))
    with pytest.raises(AssertionError, match="missing baseline report"):
        test_baseline_was_measured_with_the_pinned_versions()

    # In Gate, monkeypatched PINS still enforces so unit tests never silently skip.
    monkeypatch.delenv(BASELINE_REPORT_ENV, raising=False)
    pin_file = tmp_path / "autofix-versions.env"
    pin_file.write_text(PINS.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "PINS", pin_file)
    with pytest.raises(AssertionError, match="Unmeasured pins"):
        test_baseline_was_measured_with_the_pinned_versions()


@pytest.mark.parametrize("fixture_path", _past_update_fixtures(), ids=lambda p: p.stem)
def test_baseline_accepts_measured_past_update_fixture(fixture_path, tmp_path, monkeypatch):
    """Replay each archived dev-tool sync fixture against the recorded doc, stale marker, and report."""
    require_checkout()
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    pins = fixture["pins"]

    pin_file = tmp_path / PINS.name
    pin_file.write_text(
        "\n".join(f"{key}={value}" for key, value in pins.items()) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "PINS", pin_file)
    monkeypatch.delenv(BASELINE_REPORT_ENV, raising=False)

    # Recorded document accepts the measured historical toolchain.
    test_baseline_was_measured_with_the_pinned_versions()

    # Stale marker without this update fails naming the bumped pins.
    stale_message = _baseline_mismatch(fixture["stale_marker"], pins)
    assert stale_message is not None
    for expected in fixture["expected_stale_mismatches"]:
        assert expected in stale_message

    # Archived strict collector report is clean and satisfies the report-based check even against a stale doc.
    evidence_path = HERE / fixture["evidence_path"]
    report = json.loads(evidence_path.read_text(encoding="utf-8"))["report"]
    assert report["pins"] == pins
    assert report["installed_versions"] == {
        tool: pins[f"{tool.upper().replace('-', '_')}_VERSION"] for tool in _NINE_TOOLS
    }
    assert report["problems"] == []

    stale_doc = tmp_path / BASELINE_DOC.name
    stale_doc.write_text(fixture["stale_marker"] + "\n", encoding="utf-8")
    report_file = tmp_path / "report.json"
    report_file.write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "BASELINE_DOC", stale_doc)
    monkeypatch.setenv(BASELINE_REPORT_ENV, str(report_file))
    test_baseline_was_measured_with_the_pinned_versions()


def test_ci_workflow_measures_lint_baseline_on_pin_change_prs():
    """ci.yml measures the lint baseline on PRs and pushes to main changing autofix-versions.env."""
    require_checkout()
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]

    detect = jobs["detect-pins"]
    assert "github.event_name == 'pull_request'" in detect["if"]
    assert "github.event_name == 'push'" in detect["if"]
    assert "github.ref == 'refs/heads/main'" in detect["if"]
    assert "pins_changed" in detect["outputs"]
    detect_scripts = "\n".join(
        str(step.get("with", {}).get("script", "")) for step in detect["steps"]
    )
    assert ".github/workflows/autofix-versions.env" in detect_scripts
    detect_runs = "\n".join(str(step.get("run", "")) for step in detect["steps"])
    assert ".github/workflows/autofix-versions.env" in detect_runs

    measure = jobs["lint-baseline"]
    assert "github.event_name == 'pull_request'" in measure["if"]
    assert "github.event_name == 'push'" in measure["if"]
    assert "github.ref == 'refs/heads/main'" in measure["if"]
    assert "needs.detect-pins.outputs.pins_changed == 'true'" in measure["if"]
    measure_runs = "\n".join(str(step.get("run", "")) for step in measure["steps"])
    assert "source .github/workflows/autofix-versions.env" in measure_runs
    assert "python3 scripts/ci_lint_baseline.py --json" in measure_runs
    uploads = [
        step.get("with", {})
        for step in measure["steps"]
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert any(u.get("name") == "ci-lint-baseline" for u in uploads), uploads

    for shard_job_name in ("pytest-shards", "exec-mirror-shards"):
        shard_job = jobs[shard_job_name]
        assert "lint-baseline" in shard_job["needs"]
        downloads = [
            step
            for step in shard_job["steps"]
            if str(step.get("uses", "")).startswith("actions/download-artifact@")
            and step.get("with", {}).get("name") == "ci-lint-baseline"
        ]
        assert downloads, f"{shard_job_name} does not download the ci-lint-baseline artifact"
        shard_runs = "\n".join(str(step.get("run", "")) for step in shard_job["steps"])
        assert BASELINE_REPORT_ENV in shard_runs


def test_ci_workflows_measure_baseline_when_recorded_doc_is_stale():
    """A pin change without a matching doc entry must trigger measurement on every CI surface.

    Regression for #2275: previously lint-baseline ran only when the run's own diff touched
    autofix-versions.env, so after a pin bump merged (doc still stale until the follow-up
    record PR landed) unrelated PRs, later main pushes and whole-suite.yml fell back to the
    stale doc and failed test_baseline_was_measured_with_the_pinned_versions.
    """
    require_checkout()
    ci = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    detect = ci["jobs"]["detect-pins"]
    assert "baseline_stale" in detect["outputs"]
    detect_runs = "\n".join(str(s.get("run", "")) for s in detect["steps"])
    assert "doc_matches_pins" in detect_runs
    assert "baseline_stale" in ci["jobs"]["lint-baseline"]["if"]
    dispatch_main = "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'"
    for job in (detect, ci["jobs"]["lint-baseline"]):
        assert f"|| ({dispatch_main})" in job["if"]
    # Regression #2304: record-lint-baseline must follow lint-baseline on dispatched main runs.
    record = ci["jobs"]["record-lint-baseline"]
    assert "baseline_stale" in record["if"]
    assert f"({dispatch_main})" in record["if"]
    assert "needs.lint-baseline.result == 'success'" in record["if"]
    steps = {step["id"]: step for step in detect["steps"] if "id" in step}
    assert steps["check_pr"]["if"] == "github.event_name == 'pull_request'"
    assert "github.event_name == 'push'" in steps["check_push"]["if"]
    assert "if" not in steps["check_stale"]

    whole_path = HERE / ".github" / "workflows" / "whole-suite.yml"
    whole = yaml.safe_load(whole_path.read_text(encoding="utf-8"))
    wjobs = whole["jobs"]
    assert "lint-baseline" in wjobs
    assert "baseline_stale" in wjobs["lint-baseline"]["if"]
    suite_runs = "\n".join(str(s.get("run", "")) for s in wjobs["whole-suite"]["steps"])
    assert BASELINE_REPORT_ENV in suite_runs


def _detect_pins_step_runs(step: dict, *, event_name: str, ref: str) -> bool:
    """Whether a detect-pins step runs for the given GitHub event (only ``if`` shapes in that job)."""
    cond = step.get("if")
    if cond is None:
        return True
    if cond == "github.event_name == 'pull_request'":
        return event_name == "pull_request"
    if cond == "github.event_name == 'push' && github.ref == 'refs/heads/main'":
        return event_name == "push" and ref == "refs/heads/main"
    if cond == "github.event_name != 'push' || github.ref != 'refs/heads/main'":
        return event_name != "push" or ref != "refs/heads/main"
    raise AssertionError(f"detect-pins step if not modeled by this test: {cond!r}")


def test_detect_pins_has_the_whole_tree_for_the_baseline_check():
    """Before ``check_stale``, every CI surface must reach a full checkout with no sparse step first."""
    require_checkout()
    steps = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["detect-pins"]["steps"]
    stale_idx = next(i for i, step in enumerate(steps) if step.get("id") == "check_stale")
    scenarios = (
        ("push to main", "push", "refs/heads/main"),
        ("pull request", "pull_request", "refs/pull/1/merge"),
        ("dispatched run", "workflow_dispatch", "refs/heads/main"),
    )
    for label, event_name, ref in scenarios:
        prefix = steps[:stale_idx]
        running = [
            step for step in prefix if _detect_pins_step_runs(step, event_name=event_name, ref=ref)
        ]
        sparse_before = [
            step["name"]
            for step in running
            if str(step.get("uses", "")).startswith("actions/checkout@")
            and (step.get("with") or {}).get("sparse-checkout")
        ]
        full_before = [
            step["name"]
            for step in running
            if str(step.get("uses", "")).startswith("actions/checkout@")
            and not (step.get("with") or {}).get("sparse-checkout")
        ]
        assert (
            not sparse_before
        ), f"{label}: sparse checkout runs before check_stale: {sparse_before}"
        assert full_before, f"{label}: no full checkout runs before check_stale in detect-pins"
        assert full_before == [
            full_before[-1]
        ], f"{label}: expected exactly one full checkout before check_stale, got {full_before}"


def test_ci_jobs_never_follow_a_sparse_checkout_with_a_full_one():
    """actions/checkout v7 cannot undo an earlier sparse checkout of the same path in one job.

    It runs `git sparse-checkout disable`, then unsets `extensions.worktreeConfig`, which revives the
    first step's `core.sparseCheckout=true`. The second checkout then has only the sparse files, so
    detect-pins could not import `ci_lint_baseline` and every push run on main failed from #2276 on.
    """
    require_checkout()
    offenders = []
    for job_name, job in yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))["jobs"].items():
        sparse_paths = set()
        for step in job.get("steps") or []:
            if not str(step.get("uses", "")).startswith("actions/checkout@"):
                continue
            inputs = step.get("with") or {}
            target = str(inputs.get("path") or ".")
            if inputs.get("sparse-checkout"):
                sparse_paths.add(target)
            elif target in sparse_paths:
                offenders.append(f"{job_name}:{target}")
    assert offenders == []


def test_ci_workflow_records_lint_baseline_pr_after_merge():
    """After a pin-change PR merges to main, ci.yml reuses the measured artifact to open a PR."""
    require_checkout()
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    job = workflow["jobs"]["record-lint-baseline"]
    assert set(job["needs"]) == {"detect-pins", "lint-baseline"}
    assert "github.event_name == 'push'" in job["if"]
    assert "github.ref == 'refs/heads/main'" in job["if"]
    dispatch_main = "(github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main')"
    assert dispatch_main in job["if"]
    assert "needs.detect-pins.outputs.pins_changed == 'true'" in job["if"]
    assert "needs.detect-pins.outputs.baseline_stale == 'true'" in job["if"]
    assert "needs.lint-baseline.result == 'success'" in job["if"]
    assert job["permissions"] == {"contents": "write", "pull-requests": "write"}
    downloads = [
        step
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("actions/download-artifact@")
        and step.get("with", {}).get("name") == "ci-lint-baseline"
    ]
    assert downloads, "record-lint-baseline does not reuse the ci-lint-baseline artifact"
    runs = "\n".join(str(step.get("run", "")) for step in job["steps"])
    assert "pip install" not in runs
    assert "ci_lint_baseline.py --json" not in runs
    assert "--report" in runs
    assert "--update-doc docs/CI_LINT_BASELINE.md" in runs
    assert 'git ls-remote "$remote_url" "refs/heads/${branch}"' in runs
    assert '--force-with-lease="refs/heads/${branch}:${expected}"' in runs
    assert "gh pr create" in runs
    assert "--draft" not in runs


def test_record_lint_baseline_executes_on_main_workflow_dispatch_when_baseline_stale():
    """#2304: dispatched main runs record-lint-baseline when baseline_stale and lint-baseline succeed."""
    require_checkout()
    record = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["record-lint-baseline"]
    job_if = record["if"]
    assert job_if.startswith("${{") and job_if.endswith("}}")
    inner = job_if[4:-2].strip()
    assert inner.startswith("!cancelled()")
    assert (
        "((github.event_name == 'push' && github.ref == 'refs/heads/main') || "
        "(github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'))"
    ) in inner
    assert (
        "(needs.detect-pins.outputs.pins_changed == 'true' || "
        "needs.detect-pins.outputs.baseline_stale == 'true')"
    ) in inner
    assert inner.endswith("&& needs.lint-baseline.result == 'success'")
    assert set(record["needs"]) == {"detect-pins", "lint-baseline"}


@pytest.mark.parametrize(
    ("sources", "keeps_first"), [((0, 0), False), ((0, 1), False), ((1, 0), True)]
)
def test_record_lint_baseline_orders_publications_from_shallow_checkouts(
    tmp_path, sources, keeps_first
):
    require_checkout()
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["record-lint-baseline"]["steps"]
    step = next(step for step in steps if step.get("name") == "Open PR to record lint baseline")
    push_script = step["run"].split("\nexisting=", 1)[0]

    def git(*args: str, cwd: Path = tmp_path) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    git("init", "--bare", str(remote))
    git("init", "-b", "main", str(seed))
    doc = Path("docs/CI_LINT_BASELINE.md")
    (seed / doc).parent.mkdir()
    (seed / doc).write_text("stale baseline\n", encoding="utf-8")
    git("add", str(doc), cwd=seed)
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "seed",
        cwd=seed,
    )
    git("push", remote.as_uri(), "main", cwd=seed)
    old_main = git("rev-parse", "HEAD", cwd=seed)
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "new main",
        cwd=seed,
    )
    git("push", remote.as_uri(), "main", cwd=seed)
    main_shas = (old_main, git("rev-parse", "HEAD", cwd=seed))
    branch_ref = "refs/heads/chore/lint-baseline"

    published = ""
    for measurement, source in zip(("first", "second"), sources, strict=True):
        checkout = tmp_path / measurement
        git(
            "clone",
            "--depth=1",
            "--single-branch",
            "--branch",
            "main",
            remote.as_uri(),
            str(checkout),
        )
        assert git("rev-parse", "--is-shallow-repository", cwd=checkout) == "true"
        assert git("for-each-ref", "--format=%(refname)", "refs/remotes", cwd=checkout) == (
            "refs/remotes/origin/main"
        )
        main = main_shas[source]
        git("fetch", "--depth=1", "origin", main, cwd=checkout)
        git("checkout", "--detach", main, cwd=checkout)
        git(
            "config",
            f"url.{remote.as_uri()}.insteadOf",
            "https://x-access-token:test@github.com/example/repo.git",
            cwd=checkout,
        )
        (checkout / doc).write_text(f"{measurement} baseline\n", encoding="utf-8")
        result = subprocess.run(
            ["bash", "-c", push_script],
            cwd=checkout,
            env={
                **os.environ,
                "GH_TOKEN": "test",
                "GITHUB_REPOSITORY": "example/repo",
                "GITHUB_SHA": main,
            },
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        if measurement == "second" and keeps_first:
            expected_measurement = "first"
        else:
            published = git("rev-parse", "HEAD", cwd=checkout)
            expected_measurement = measurement
        assert git("--git-dir", str(remote), "rev-parse", branch_ref) == published
        assert git("--git-dir", str(remote), "show", f"{branch_ref}:{doc}") == (
            f"{expected_measurement} baseline"
        )


def test_record_lint_baseline_edit_keeps_earlier_merge_shas(tmp_path):
    """Editing the open chore/lint-baseline PR must keep every earlier measured merge SHA."""
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["record-lint-baseline"]["steps"]
    step = next(step for step in steps if step.get("name") == "Open PR to record lint baseline")
    edit_script = (
        "set -euo pipefail\nbranch=chore/lint-baseline\nexisting="
        + step["run"].split("\nexisting=", 1)[1]
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "gh.log"
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "argv = sys.argv[1:]\n"
        "if argv[:2] == ['pr', 'list']:\n"
        "    print('123')\n"
        "elif argv[:2] == ['pr', 'view']:\n"
        "    print(os.environ['FAKE_BODY'])\n"
        "elif argv[:2] == ['pr', 'edit']:\n"
        "    with open(os.environ['FAKE_LOG'], 'w') as fh:\n"
        "        json.dump(argv, fh)\n"
        "else:\n"
        "    sys.exit('unexpected gh call: %r' % argv)\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    old_sha, new_sha = "a" * 40, "b" * 40
    old_body = f"Automated measurement after `{old_sha}` landed. (`record-lint-baseline`)"

    def run(body: str, sha: str) -> str:
        result = subprocess.run(
            ["bash", "-c", edit_script],
            env={
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "GH_TOKEN": "test",
                "GITHUB_REPOSITORY": "example/repo",
                "GITHUB_SHA": sha,
                "FAKE_BODY": body,
                "FAKE_LOG": str(log),
            },
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        argv = json.loads(log.read_text(encoding="utf-8"))
        return argv[argv.index("--body") + 1]

    edited = run(old_body, new_sha)
    assert old_sha in edited and new_sha in edited
    assert edited.startswith(old_body)
    # Idempotent: a re-run for a SHA already recorded does not append it again.
    assert run(edited, new_sha).count(new_sha) == 1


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
    monkeypatch.delenv(BASELINE_REPORT_ENV, raising=False)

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
