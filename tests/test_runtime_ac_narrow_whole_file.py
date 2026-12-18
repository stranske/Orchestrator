"""A whole-file pytest check narrows to the tests its issue names (2026-12-18).

Counter_Risk#1315 named `tests/pipeline/test_run_pipeline.py` on four lines and one targeted test
(`-k test_weekly_review_...`) that "should finish in under two minutes". Authoring kept only the
path, so every shadow head ran the 171-test file four times and timed out at 120 s (all 20
timed-out rows ever recorded). The lines below are that issue's own task and acceptance lines.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import runtime_ac  # noqa: E402

FILE = "tests/pipeline/test_run_pipeline.py"
NAME = "test_weekly_review_reconcile_all_programs_totals_on_a_consistent_basis_after_repo_cash"
COUNTER_RISK_1315 = f"""## Tasks

- [ ] Use the existing holdings Repo Cash fixture to capture pre-overlay and adjusted totals in `{FILE}`.
- [ ] Trace the exact class rollup and reconciliation inputs in `src/counter_risk/pipeline/run.py`.
- [ ] Add a real shortfall control to the strict monthly pipeline test in `{FILE}`.
- [ ] Add the focused `{NAME}` regression in `{FILE}`.

## Acceptance Criteria

- [ ] A material shortfall still produces the existing reconciliation finding.
- [ ] The focused regression named in Tasks demonstrates these results under `python -m pytest {FILE} -k {NAME}`. The targeted check should finish in under two minutes.
"""


def _commands(body: str) -> list[str]:
    spec = runtime_ac.author_issue_spec("o/r#1", body)
    return [
        check["command"]
        for criterion in spec["acceptance_criteria"]
        for check in criterion["checks"]
        if check["type"] == "command"
    ]


def test_counter_risk_1315_runs_the_named_test_not_the_whole_file():
    commands = _commands(COUNTER_RISK_1315)
    node = f"{FILE}::{NAME}"
    # Four lines name the file; every one now runs the one test the issue targets, and as one
    # distinct command it executes once (#1893).
    assert commands == [runtime_ac.PYTEST_NODE_PREFIX_TEXT + " " + node] * 4
    # Still the admitted node shape: it runs with ORCH_RUNTIME_AC_ALLOW_COMMANDS off.
    assert runtime_ac.machine_shaped_pytest_node(commands[0]) == node


def test_selector_and_backticked_names_narrow_within_a_line():
    nodes = runtime_ac._issue_named_test_nodes
    assert nodes("run `pytest tests/a.py -k test_b`") == ["tests/a.py::test_b"]
    assert nodes("run pytest tests/a.py -k 'test_b'.") == ["tests/a.py::test_b"]
    assert nodes("add `test_b` and `test_c` to `tests/a.py`") == [
        "tests/a.py::test_b",
        "tests/a.py::test_c",
    ]
    # Not one named test: the whole file stays, exactly as before.
    assert nodes("run pytest tests/a.py -k 'test_b or test_c'") == ["tests/a.py"]
    assert nodes("run pytest tests/a.py -k test_b and test_c") == ["tests/a.py"]
    assert nodes("run pytest tests/a.py -k not test_b") == ["tests/a.py"]
    assert nodes("run pytest tests/a.py -k repo_cash") == ["tests/a.py"]
    assert nodes("update tests/a.py") == ["tests/a.py"]
    # Two bare paths: a backticked name cannot be placed, so nothing narrows.
    assert nodes("add `test_b` to tests/a.py and tests/c.py") == ["tests/a.py", "tests/c.py"]
    # An explicit node is kept as written.
    assert nodes("keep tests/a.py::test_d green beside `test_b`") == ["tests/a.py::test_d"]


def test_a_file_named_alone_narrows_only_to_tests_the_issue_names_in_that_file():
    body = """## Acceptance Criteria

- [ ] `tests/a.py::test_b` passes.
- [ ] Update tests/a.py and tests/c.py.
"""
    assert _commands(body) == [
        runtime_ac.PYTEST_NODE_PREFIX_TEXT + " tests/a.py::test_b",
        runtime_ac.PYTEST_NODE_PREFIX_TEXT + " tests/a.py::test_b",
        runtime_ac.PYTEST_NODE_PREFIX_TEXT + " tests/c.py",
    ]
