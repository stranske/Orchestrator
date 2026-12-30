"""Shards must preserve the whole suite and the existing aggregate verification rules."""

import contextlib
import importlib.util
import json
import os
import pathlib
import shlex
import shutil
import sqlite3
import subprocess
import sys
from collections import Counter
from unittest.mock import Mock

import pytest
import yaml

import capabilities
import feedback
import node_test_inventory
import verify


def test_shard_lists_partition_every_collected_test_exactly_once():
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q"],
        cwd=verify.ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    ids = [
        line
        for line in proc.stdout.splitlines()
        if "::" in line and line.split("::", 1)[0].endswith(".py")
    ]
    assert ids, proc.stdout
    plan = verify.shard_plan()
    modules = [module for shard in plan for module in shard]
    collected_modules = {node.split("::", 1)[0] for node in ids}
    assert set(modules) == collected_modules, (
        f"unassigned modules: {sorted(collected_modules - set(modules))}; "
        f"stale modules: {sorted(set(modules) - collected_modules)}"
    )
    assigned = [
        node
        for shard in plan
        for module in shard
        for node in ids
        if node.split("::", 1)[0] == module
    ]
    assert Counter(assigned) == Counter(ids)
    assert len(modules) == len(set(modules))
    if verify.tree_shape()[0] == verify.CHECKOUT:
        node_test_inventory.check_tracked_inventory(verify.ROOT)
    node_plan = node_test_inventory.assign_shards(plan, collected_nodeids=assigned)
    expected_suites = Counter(suite.path for suite in node_test_inventory.automated_suites())
    assert Counter(suite.path for shard in node_plan for suite in shard) == expected_suites
    for suite in (suite for shard in node_plan for suite in shard):
        assert (verify.ROOT / suite.path).is_file(), suite.path


def test_shard_plan_rejects_duplicate_modules(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "test-shards.json").write_text(
        json.dumps({"shards": [["tests/test_a.py"], ["tests/test_a.py"]]})
    )
    monkeypatch.setattr(verify, "ROOT", tmp_path)

    with pytest.raises(ValueError, match="invalid or duplicate modules"):
        verify.shard_plan()


def test_shard_plan_rejects_parent_path_components(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "test-shards.json").write_text(
        json.dumps({"shards": [["tests/../test_a.py"]]})
    )
    monkeypatch.setattr(verify, "ROOT", tmp_path)

    with pytest.raises(ValueError, match="invalid or duplicate modules"):
        verify.shard_plan()


@pytest.fixture
def summaries(tmp_path, monkeypatch):
    monkeypatch.setattr(node_test_inventory, "SUPPORTED_NODE_SUITES", ())
    plan = [["a.py"], ["b.py"], ["c.py"]]
    monkeypatch.setattr(verify, "shard_plan", lambda: plan)
    identity = verify.shard_identity(plan)
    shape, _ = verify.tree_shape()
    for index, summary in enumerate(
        ["4 passed, 1 skipped in 1s", "3 passed, 1 xfailed in 2s", "2 passed in 3s"], 1
    ):
        (tmp_path / f"shard-{index}.json").write_text(
            json.dumps(
                {
                    "shard": f"{index}/3",
                    "plan": identity,
                    "shape": shape,
                    "output": f"fixture says 999 passed\n{summary}\n",
                    "returncode": 0,
                    "test_inventory": [
                        [f"shard{index}", f"test_{n}"] for n in range({1: 5, 2: 4, 3: 2}[index])
                    ],
                    "collection_skip_records": [],
                    "inventory_error": None,
                    "verdicts": {f"gate{index}": {"check": {"outcome": "passed", "message": ""}}},
                    "skip_records": (
                        [{"outcome": "skipped", "message": "widget absent"}] if index == 1 else []
                    ),
                }
            )
        )
    return tmp_path


def test_aggregate_fails_when_a_shard_summary_is_missing(summaries):
    (summaries / "shard-2.json").unlink()
    with pytest.raises(ValueError, match="summary for shard 2/3"):
        verify.aggregate_pytest(summaries)


def test_aggregate_resolves_and_digests_one_plan(summaries, monkeypatch):
    resolve = Mock(wraps=verify.shard_plan)
    identity = Mock(wraps=verify.shard_identity)
    monkeypatch.setattr(verify, "shard_plan", resolve)
    monkeypatch.setattr(verify, "shard_identity", identity)

    assert verify.aggregate_pytest(summaries)["passed"] == 9
    resolve.assert_called_once_with()
    identity.assert_called_once_with([["a.py"], ["b.py"], ["c.py"]])


def test_aggregate_sums_counts_and_keeps_the_collected_equality(summaries, monkeypatch):
    # JUnit's totals deliberately disagree; only the printed summaries may supply counts.
    (summaries / "shard-1.xml").write_text('<testsuite tests="999999" failures="999999"/>')
    result = verify.aggregate_pytest(summaries)
    assert (result["passed"], result["failed"], result["skipped"], result["collected"]) == (
        9,
        0,
        1,
        11,
    )
    assert result["counts"]["xfailed"] == 1
    assert len(result["verdicts"]) == 3
    assert len(result["skip_records"]) == 1
    # Native shard records carry the exact testcase identities even when their
    # printed summary includes a collection-level skip.
    path = summaries / "shard-1.json"
    record = json.loads(path.read_text())
    record.update(
        test_inventory=[["a", f"test_{i}"] for i in range(4)],
        collection_skip_records=[
            {"outcome": "skipped", "message": "collection skipped", "name": "tests.collection"}
        ],
        skip_records=[],
        inventory_error=None,
    )
    path.write_text(json.dumps(record))
    native = verify.aggregate_pytest(summaries)
    assert native["collected"] == 10 and native["skipped"] == 0
    assert len(native["collection_skip_records"]) == 1
    record["inventory_error"] = "malformed XML"
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="testcase inventory"):
        verify.aggregate_pytest(summaries)
    record.pop("test_inventory")
    record["inventory_error"] = None
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="testcase inventory"):
        verify.aggregate_pytest(summaries)
    record["test_inventory"] = []
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="testcase inventory"):
        verify.aggregate_pytest(summaries)
    record["test_inventory"] = [["shard1", f"test_{n}"] for n in range(5)]
    record["collection_skip_records"] = []
    record["inventory_error"] = None
    record["skip_records"] = [{"outcome": "skipped", "message": "widget absent"}]
    path.write_text(json.dumps(record))

    assert not verify._floor_problems({"collected": 11, "passed": 10}, result)
    assert verify._floor_problems({"collected": 10, "passed": 10}, result)
    assert verify._floor_problems({"collected": 12, "passed": 10}, result)
    # Two distinct collected identities are required: duplicate delivery cannot
    # hide the missing test merely by preserving summed counts/floor equality.
    pair = summaries / "pair"
    pair.mkdir()
    first = json.loads((summaries / "shard-1.json").read_text())
    pair_plan = [["a.py"], ["b.py"]]
    pair_identity = verify.shard_identity(pair_plan)
    with monkeypatch.context() as patch:
        patch.setattr(verify, "shard_plan", lambda: pair_plan)
        for index in (1, 2):
            row = {
                **first,
                "shard": f"{index}/2",
                "plan": pair_identity,
                "output": "1 passed in 1s",
                "test_inventory": [["full.module.C", f"test_{index}"]],
                "skip_records": [],
                "collection_skip_records": [],
                "inventory_error": None,
            }
            (pair / f"shard-{index}.json").write_text(json.dumps(row))
        unique = verify.aggregate_pytest(pair)
        assert unique["collected"] == 2 and not verify._floor_problems(
            {"collected": 2, "passed": 2}, unique
        )
        second = json.loads((pair / "shard-2.json").read_text())
        second["test_inventory"] = [["full.module.C", "test_1"]]
        (pair / "shard-2.json").write_text(json.dumps(second))
        with pytest.raises(ValueError, match="duplicate testcase identity across shards"):
            verify.aggregate_pytest(pair)
        second.pop("test_inventory")
        (pair / "shard-2.json").write_text(json.dumps(second))
        with pytest.raises(ValueError, match="testcase inventory"):
            verify.aggregate_pytest(pair)


def test_failed_shard_counts_reach_the_existing_verifier(summaries):
    path = summaries / "shard-2.json"
    record = json.loads(path.read_text())
    record.update(output="2 passed, 1 failed, 1 xfailed in 2s", returncode=1)
    path.write_text(json.dumps(record))
    result = verify.aggregate_pytest(summaries)
    assert (result["passed"], result["failed"], result["collected"]) == (8, 1, 11)


@pytest.mark.parametrize(
    "mutation,match",
    [
        ({"output": "nothing ran"}, "missing printed pytest summary for shard 2/3"),
        ({"returncode": 3}, "shard 2/3 failed"),
        ({"plan": "old"}, "shard 2/3: wrong"),
        ({"shape": "wrong"}, "shard 2/3: wrong"),
    ],
)
def test_bad_shard_cannot_read_as_green(summaries, mutation, match):
    path = summaries / "shard-2.json"
    data = json.loads(path.read_text())
    data.update(mutation)
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match=match):
        verify.aggregate_pytest(summaries)


def test_aggregate_uses_the_normal_verifier_and_ceilings(summaries, monkeypatch):
    @contextlib.contextmanager
    def state():
        yield {"line": "test", "ledger": None}

    monkeypatch.setattr(verify, "private_state", state)
    monkeypatch.setattr(
        verify,
        "declared_rows_at_start",
        lambda _: {"state": "absent", "declared": 0, "missing": None},
    )
    monkeypatch.setattr(
        verify, "load_floor", lambda: {"collected": 11, "passed": 10, "skipped_max": 0}
    )
    monkeypatch.setattr(verify, "selftest_modules", lambda: [])
    monkeypatch.setattr(
        verify, "run_selftests", lambda *a, **kw: {"ok": [], "failed": {}, "skipped": {}}
    )
    monkeypatch.setattr(verify, "run_pytest", lambda **kw: pytest.fail("aggregate reran pytest"))
    monkeypatch.setattr(verify, "run_gates", lambda **kw: {})
    monkeypatch.setattr(verify, "absent_entrypoint_line", lambda _: None)
    code, text = verify.verify(aggregate=summaries)
    assert code == 1
    assert "CEILING exceeded" in text
    assert "11 collected; floor 11" in text


def test_only_final_printed_summary_supplies_counts(tmp_path, monkeypatch):
    result = verify.parse_pytest_output(
        "1 passed in 1s\nfixture: 999 failed\n2 passed, 1 skipped in 2s\n"
    )
    assert (result["passed"], result["skipped"], result["failed"]) == (2, 1, 0)
    # Item inventory is independent from the outcome summary: subtest/teardown
    # failures remain failures, and collection skips are diagnostics, not items.
    cases = [
        (
            "3 failed in 1s",
            '<testcase classname="m" name="test_parent"><failure/><failure/><failure/></testcase>',
            1,
            3,
            0,
            0,
        ),
        (
            "1 passed, 1 skipped in 1s",
            '<testcase classname="" name="tests.module"><skipped message="collection skipped"/></testcase><testcase classname="m" name="test_ok"/>',
            1,
            0,
            0,
            1,
        ),
        (
            "1 skipped, 1 xfailed in 1s",
            '<testcase classname="m" name="test_skip"><skipped message="real runtime skip"/></testcase><testcase classname="m" name="test_xfail"><skipped type="pytest.xfail"/></testcase>',
            2,
            0,
            1,
            0,
        ),
        (
            "2 passed in 1s",
            '<testcase classname="a.C" name="test_same"/><testcase classname="b.C" name="test_same"/>',
            2,
            0,
            0,
            0,
        ),
        (
            "1 passed, 1 error in 1s",
            '<testcase classname="m" name="test_teardown"/><testcase classname="m" name="test_teardown"><error/></testcase>',
            1,
            1,
            0,
            0,
        ),
    ]
    xml = tmp_path / "items.xml"
    for summary, body, collected, failed, skipped, collection_skips in cases:
        xml.write_text('<testsuite tests="999999" failures="0">' + body + "</testsuite>")
        parsed = verify.parse_pytest_output(summary, returncode=int(bool(failed)), junit=xml)
        assert (
            parsed["collected"],
            parsed["failed"],
            parsed["skipped"],
            len(parsed["collection_skip_records"]),
        ) == (collected, failed, skipped, collection_skips)
        assert parsed["returncode"] == int(bool(failed)) and parsed["inventory_error"] is None
        assert len(parsed["skip_records"]) == skipped
    for broken in (
        "<garbage/>",
        "<testsuites/>",
        "<testsuite",
        '<testsuite><testcase classname="" name="unknown"><skipped message="not a collection marker"/></testcase></testsuite>',
    ):
        xml.write_text(broken)
        parsed = verify.parse_pytest_output("1 passed in 1s", junit=xml)
        assert parsed["collected"] == 0 and parsed["inventory_error"]
    xml.unlink()
    assert verify.parse_pytest_output("1 passed in 1s", junit=xml)["inventory_error"]
    missing = verify.parse_pytest_output("1 passed in 1s", junit=xml)
    monkeypatch.setattr(verify, "shard_plan", lambda: [["inert.py"]])
    monkeypatch.setattr(verify, "run_pytest", lambda **kwargs: missing)
    monkeypatch.setattr(node_test_inventory, "SUPPORTED_NODE_SUITES", ())
    monkeypatch.setattr(verify, "private_state", lambda: contextlib.nullcontext({}))
    monkeypatch.setattr(verify, "COVERAGE", False)
    code, _ = verify.run_pytest_shard("1/1", tmp_path / "shard")
    assert code == 1  # Green summary never clears missing expected identity evidence.


@pytest.mark.needs_xdist
@pytest.mark.needs_coverage_module
def test_xdist_shard_coverage_measures_worker_execution(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "config").mkdir()
    (tmp_path / "src/widget.py").write_text("def answer():\n    return 42\n")
    (tmp_path / "test_widget.py").write_text(
        "from widget import answer\ndef test_answer():\n    assert answer() == 42\n"
    )
    (tmp_path / "config/test-shards.json").write_text(json.dumps({"shards": [["test_widget.py"]]}))
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["src"]\n'
        '[tool.coverage.run]\nparallel = true\nsource = ["src"]\n'
    )
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    monkeypatch.setattr(node_test_inventory, "SUPPORTED_NODE_SUITES", ())
    monkeypatch.setattr(verify, "COVERAGE", True)
    monkeypatch.setenv("COVERAGE_FILE", str(tmp_path / ".coverage.shard-1"))
    monkeypatch.setenv("VERIFY_PYTEST_WORKERS", "2")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    code, output = verify.run_pytest_shard("1/1", tmp_path / "evidence")
    assert code == 0, output
    report = tmp_path / "worker-coverage.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "coverage",
            "json",
            "--data-file=.coverage.shard-1.pytest",
            "-o",
            str(report),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    files = json.loads(report.read_text())["files"]
    widget = next(name for name in files if name.endswith("widget.py"))
    assert 2 in files[widget]["executed_lines"]


@pytest.mark.needs_coverage_module
@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("verdict", [0, 1])
def test_aggregate_coverage_requires_every_shard_without_changing_verdict(
    tmp_path, monkeypatch, capsys, missing, verdict
):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (tmp_path / "run.py").write_text("answer = 42\n")
    monkeypatch.delenv("COVERAGE_FILE", raising=False)
    for index in (1, 2):
        if missing and index == 2:
            continue
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "coverage",
                "run",
                f"--data-file={evidence / f'.coverage.shard-{index}.pytest'}",
                "run.py",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
    # Stale JSON must not survive an incomplete measurement.
    (tmp_path / "coverage.json").write_text('{"stale": true}')
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    monkeypatch.setattr(verify, "COVERAGE", False)
    monkeypatch.setattr(verify, "shard_plan", lambda: [["a.py"], ["b.py"]])
    monkeypatch.setattr(verify, "verify", lambda **kw: (verdict, "verification verdict\n"))
    monkeypatch.setattr(sys, "argv", ["verify.py", "--aggregate", str(evidence), "--coverage"])
    assert verify.main() == verdict
    output = capsys.readouterr().out
    report = tmp_path / "coverage.json"
    if missing:
        assert "coverage: NOT PUBLISHED, shard 2/2 has no data" in output
        assert "0%" not in output
        assert not report.exists()
    else:
        assert "coverage: combined" in output
        assert "run.py" in json.loads(report.read_text())["files"]


@pytest.fixture
def shard_planner():
    planner_path = pathlib.Path(__file__).resolve().parents[1] / "tools" / "make_test_shards.py"
    spec = importlib.util.spec_from_file_location("make_test_shards", planner_path)
    assert spec is not None and spec.loader is not None
    make_test_shards = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(make_test_shards)
    return make_test_shards


def test_generated_shard_runs_python_and_its_node_bridge(
    shard_planner, tmp_path, monkeypatch, capsys
):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_python.py").write_text(
        "import json\n"
        "import sys\n"
        "from pathlib import Path\n"
        "def test_python():\n"
        "    assert 6 * 7 == 42\n"
        "if __name__ == '__main__':\n"
        "    assert sys.argv[1] == '--pytest-results'\n"
        "    verdicts = json.loads(Path(sys.argv[2]).read_text())\n"
        "    assert verdicts['test_python']['test_python']['outcome'] == 'passed'\n"
        "    print('approved-scope Python check passed')\n"
    )
    (tests / "test_bridge.py").write_text(
        "import subprocess\n"
        "def test_node_bridge():\n"
        "    result = subprocess.run(\n"
        "        ['node', '--test', '--test-isolation=none', 'tests/test_bridged.js'],\n"
        "        capture_output=True, text=True, timeout=30,\n"
        "    )\n"
        "    assert result.returncode == 0, result.stdout + result.stderr\n"
    )
    suite = tests / "test_bridged.js"
    suite_source = (
        "const test = require('node:test');\n"
        "const assert = require('node:assert/strict');\n"
        "test('bridged arithmetic', () => assert.equal(6 * 7, 42));\n"
    )
    suite.write_text(suite_source)
    direct = tests / "test_direct.js"
    direct_source = (
        "const { test } = require('node:test');\n"
        "const assert = require('node:assert/strict');\n"
        "const fs = require('node:fs');\n"
        "test('private state', () => {\n"
        "  const ledger = process.env.ORCH_CAPABILITIES_PATH;\n"
        "  const brain = process.env.ORCH_FEEDBACK_DB;\n"
        "  assert.notEqual(ledger, process.env.FIXTURE_SOURCE_LEDGER);\n"
        "  assert.notEqual(brain, process.env.FIXTURE_SOURCE_BRAIN);\n"
        "  assert.equal(fs.readFileSync(ledger, 'utf8'), '{}\\n');\n"
        "  assert.ok(fs.readFileSync(brain).includes('approved-scope'));\n"
        "  fs.appendFileSync(ledger, 'private write');\n"
        "  fs.appendFileSync(brain, 'private write');\n"
        "  fs.appendFileSync(process.env.FIXTURE_OBSERVED, JSON.stringify([ledger, brain])"
        " + '\\n');\n"
        "});\n"
    )
    direct.write_text(direct_source)
    (tests / "test_standalone.js").write_text(
        "throw new Error('standalone witness must retain its file-level entry point');\n"
    )
    monkeypatch.setattr(
        node_test_inventory,
        "SUPPORTED_NODE_SUITES",
        (
            node_test_inventory.NodeSuite("tests/test_direct.js", gate_job="fixture-node-gate"),
            node_test_inventory.NodeSuite("tests/test_standalone.js"),
            node_test_inventory.NodeSuite(
                "tests/test_bridged.js", pytest_nodeid="tests/test_bridge.py::test_node_bridge"
            ),
        ),
    )
    ledger = tmp_path / "source-ledger.json"
    ledger.write_text("{}\n")
    brain = tmp_path / "source-brain.db"
    with contextlib.closing(sqlite3.connect(brain)) as db:
        db.execute("CREATE TABLE control (value TEXT)")
        db.execute("INSERT INTO control VALUES ('approved-scope')")
        db.commit()
    original_brain = brain.read_bytes()
    observed = tmp_path / "observed.jsonl"
    monkeypatch.setattr(capabilities, "REG", ledger)
    monkeypatch.setattr(feedback, "DB_PATH", brain)
    for key, value in {
        capabilities.LEDGER_PATH_ENV: ledger,
        feedback.DB_PATH_ENV: brain,
        "FIXTURE_SOURCE_LEDGER": ledger,
        "FIXTURE_SOURCE_BRAIN": brain,
        "FIXTURE_OBSERVED": observed,
    }.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.delenv(verify.LIVE_STATE_ENV, raising=False)
    junit = tmp_path / "timings.xml"
    junit.write_text('<testsuite><testcase classname="tests.test_python" time="1"/></testsuite>')
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("VERIFY_PYTEST_WORKERS", "0")
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    monkeypatch.setattr(verify, "COVERAGE", False)
    monkeypatch.setattr(verify, "FLOOR", tmp_path / ".verify-floor.json")
    verify.FLOOR.write_text(json.dumps({"collected": 2, "passed": 2}))
    monkeypatch.setattr(verify, "MODULES", tmp_path)
    monkeypatch.setattr(verify, "GATES", (("approved-scope control", ["test_python.py"]),))

    plan = shard_planner.make_plan(junit, tmp_path, 2)
    assert plan["shards"] == [["tests/test_bridge.py"], ["tests/test_python.py"]]
    nodeid = "tests/test_bridge.py::test_node_bridge"
    with pytest.raises(ValueError, match="missing or duplicate pytest bridge"):
        node_test_inventory.assign_shards([["tests/test_python.py"]])
    for bad_collection in ([], [nodeid, nodeid]):
        with pytest.raises(ValueError, match="missing or duplicate pytest bridge"):
            node_test_inventory.assign_shards(plan["shards"], collected_nodeids=bad_collection)
    with monkeypatch.context() as patch:
        suites = node_test_inventory.SUPPORTED_NODE_SUITES
        patch.setattr(node_test_inventory, "SUPPORTED_NODE_SUITES", (*suites, suites[0]))
        with pytest.raises(ValueError, match="duplicate paths"):
            node_test_inventory.supported_suites()
    config = tmp_path / "config"
    config.mkdir()
    (config / "test-shards.json").write_text(json.dumps(plan))
    output = tmp_path / "shard-results"

    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["verify.py", *args])
        code = verify.main()
        return code, capsys.readouterr().out

    def assert_inventory(summary, *, direct_ran=True):
        expected = ["tests/test_bridged.js"]
        if direct_ran:
            expected.append("tests/test_direct.js")
        assert f"{len(expected)} suite(s), " in summary, summary
        assert [
            line.split()[3].rstrip(":")
            for line in summary.splitlines()
            if line.startswith("    Node suite ")
        ] == expected

    code, summary = invoke()
    assert code == 0 and "2 passed" in summary, summary
    assert "private copy, deleted after the run" in summary
    assert "approved-scope control ok  approved-scope Python check passed" in summary
    assert_inventory(summary)

    code, summary = invoke("--pytest-shard", "1/2", "--shard-output", str(output))
    assert code == 0 and "1 suite(s), 1 passed" in summary, summary
    receipt = json.loads((output / "shard-1.json").read_text())
    assert receipt["test_inventory"] == [["tests.test_bridge", "test_node_bridge"]]
    code, summary = invoke("--pytest-shard", "2/2", "--shard-output", str(output))
    assert code == 0 and "0 suite(s)" in summary, summary
    control = json.loads((output / "shard-2.json").read_text())
    assert control["verdicts"]["test_python"]["test_python"]["outcome"] == "passed"
    code, summary = invoke("--aggregate", str(output))
    assert code == 0 and "2 passed" in summary, summary
    assert "approved-scope control ok  approved-scope Python check passed" in summary
    assert_inventory(summary, direct_ran=False)

    record_path = output / "shard-2.json"
    control["node_suites"] = [["tests/test_bridged.js", ""]]
    record_path.write_text(json.dumps(control))
    code, summary = invoke("--aggregate", str(output))
    assert code == 1 and "Node suite inventory differs from plan" in summary, summary

    suite.write_text(suite_source.replace("6 * 7, 42", "6 * 7, 41"))
    code, summary = invoke()
    assert code == 1 and "Node suite FAIL tests/test_bridged.js" in summary, summary
    assert "Node suite PASS tests/test_direct.js" in summary
    assert_inventory(summary)

    suite.write_text(suite_source)
    direct.write_text(direct_source.replace("includes('approved-scope')", "includes('broken')"))
    code, summary = invoke()
    assert code == 1 and "Node suite FAIL tests/test_direct.js" in summary, summary
    assert "Node suite PASS tests/test_bridged.js" in summary
    assert "2 passed, 0 failed" in summary
    assert_inventory(summary)

    direct.write_text(direct_source)
    code, summary = invoke()
    assert code == 0 and "2 passed" in summary, summary
    assert_inventory(summary)

    runs = [json.loads(line) for line in observed.read_text().splitlines()]
    assert len(runs) == 3
    assert len({directory for directory, _ in runs}) == len(runs)
    assert all(not pathlib.Path(path).exists() for run in runs for path in run)
    assert ledger.read_text() == "{}\n"
    assert brain.read_bytes() == original_brain
    assert os.environ[capabilities.LEDGER_PATH_ENV] == str(ledger)
    assert os.environ[feedback.DB_PATH_ENV] == str(brain)


@pytest.fixture
def planner_junit(shard_planner, tmp_path, monkeypatch):
    monkeypatch.setattr(node_test_inventory, "SUPPORTED_NODE_SUITES", ())
    (tmp_path / "tests").mkdir()
    for name in ("a", "b", "c", "untimed"):
        (tmp_path / f"tests/test_{name}.py").touch()
    junit = tmp_path / "timings.xml"
    junit.write_text(
        "<testsuite>"
        '<testcase classname="tests.test_a.TestClass" time="2"/>'
        '<testcase classname="tests.test_a.TestClass" time="4"/>'
        '<testcase classname="tests.test_b" time="2"/>'
        '<testcase classname="tests.test_c" time="10"/>'
        "</testsuite>"
    )
    collected = "\n".join(
        f"tests/test_{name}.py::test_example" for name in ("a", "b", "c", "untimed")
    )
    monkeypatch.setattr(
        shard_planner.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a, 0, collected, ""),
    )
    return shard_planner, junit, tmp_path


def test_make_plan_aggregates_module_timings_and_defaults_to_median(planner_junit):
    planner, junit, root = planner_junit
    plan = planner.make_plan(junit, root, 2)
    assert plan == planner.make_plan(junit, root, 2)
    # Measured modules: a=6, b=2, c=10; untimed gets median 6. Greedy placement
    # puts c then b in shard 1, and a then untimed in shard 2 (load tie by index).
    assert plan["untimed_modules"] == ["tests/test_untimed.py"]
    assert plan["estimated_test_seconds"] == [12.0, 12.0]
    assert plan["shards"] == [
        ["tests/test_b.py", "tests/test_c.py"],
        ["tests/test_a.py", "tests/test_untimed.py"],
    ]


@pytest.mark.parametrize("duration", ["NaN", "inf", "-inf", "-1"])
def test_make_plan_rejects_invalid_junit_durations(planner_junit, duration):
    planner, junit, root = planner_junit
    junit.write_text(
        f'<testsuite><testcase classname="tests.test_a" time="{duration}"/></testsuite>'
    )
    with pytest.raises(ValueError, match="invalid JUnit duration"):
        planner.make_plan(junit, root, 2)


# ---------------------------------------------------------------- registration-free assignment
# A new test module needs no edit to config/test-shards.json: modules no pin names are placed by a
# stable hash of their path (src/shard_plan.py). These tests pin that, and the guarantees it keeps.


def _tree(tmp_path, pins, names):
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "tests").mkdir(exist_ok=True)
    for name in names:
        (tmp_path / "tests" / name).write_text("def test_x():\n    pass\n")
    (tmp_path / "config" / "test-shards.json").write_text(json.dumps({"shards": pins}))
    return tmp_path


def test_a_new_unlisted_test_module_runs_in_exactly_one_shard(tmp_path, monkeypatch):
    # The deliberate-break demo: this module is in NO list, and the plan still runs it once.
    root = _tree(
        tmp_path,
        [["tests/test_a.py"], ["tests/test_b.py"], ["tests/test_c.py"]],
        ["test_a.py", "test_b.py", "test_c.py", "test_brand_new.py"],
    )
    monkeypatch.setattr(verify, "ROOT", root)
    modules = [module for shard in verify.shard_plan() for module in shard]
    assert modules.count("tests/test_brand_new.py") == 1
    assert len(modules) == len(set(modules))
    assert set(modules) == {f"tests/test_{n}.py" for n in ("a", "b", "c", "brand_new")}


def test_adding_a_module_never_moves_another(tmp_path):
    import shard_plan

    pins = [["tests/test_a.py"], ["tests/test_b.py"], ["tests/test_c.py"]]
    names = [f"test_extra_{i}.py" for i in range(12)]
    root = _tree(tmp_path, pins, ["test_a.py", "test_b.py", "test_c.py", *names])
    before = {m: i for i, shard in enumerate(shard_plan.resolve(root)) for m in shard}
    (root / "tests" / "test_one_more.py").write_text("def test_x():\n    pass\n")
    after = {m: i for i, shard in enumerate(shard_plan.resolve(root)) for m in shard}
    assert {m: i for m, i in after.items() if m in before} == before
    assert "tests/test_one_more.py" in after
    # Placement depends on the path alone, so it is the same in every process and every job.
    assert shard_plan.hash_shard("tests/test_one_more.py", 3) == after["tests/test_one_more.py"]


def test_a_pin_wins_over_the_hash_and_pins_still_may_not_repeat(tmp_path):
    import shard_plan

    free = shard_plan.hash_shard("tests/test_a.py", 2)
    pins = [[], []]
    pins[1 - free] = ["tests/test_a.py"]
    pins[free] = ["tests/test_b.py"]
    root = _tree(tmp_path, pins, ["test_a.py", "test_b.py"])
    assert "tests/test_a.py" in shard_plan.resolve(root)[1 - free]
    assert shard_plan.unpinned(root) == []
    with pytest.raises(ValueError, match="invalid or duplicate modules"):
        shard_plan.resolve(root, [["tests/test_a.py"], ["tests/test_a.py"]])


def test_discovery_matches_pytest_defaults_and_skips_other_files(tmp_path):
    import shard_plan

    root = _tree(tmp_path, [["tests/test_a.py"]], ["test_a.py", "helper.py", "thing_test.py"])
    (root / "tests" / "sub").mkdir()
    (root / "tests" / "sub" / "test_nested.py").write_text("")
    (root / "tests" / ".hidden").mkdir()
    (root / "tests" / ".hidden" / "test_ignored.py").write_text("")
    (root / "tests" / "test_bridged.js").write_text("")
    assert shard_plan.discover_modules(root) == [
        "tests/sub/test_nested.py",
        "tests/test_a.py",
        "tests/thing_test.py",
    ]


def test_summary_reads_zero_unpinned_for_a_fully_pinned_plan(tmp_path):
    # Question 4 of the latched-gate check: the drained rendering must be reachable.
    import shard_plan

    root = _tree(tmp_path, [["tests/test_a.py"], ["tests/test_b.py"]], ["test_a.py", "test_b.py"])
    assert "0 unpinned" in shard_plan.summary(root)
    (root / "tests" / "test_new.py").write_text("")
    assert "1 unpinned" in shard_plan.summary(root)


def test_the_resolved_plan_is_the_shard_identity(tmp_path, monkeypatch):
    import shard_plan

    root = _tree(tmp_path, [["tests/test_a.py"], ["tests/test_b.py"]], ["test_a.py", "test_b.py"])
    monkeypatch.setattr(verify, "ROOT", root)
    first = verify.shard_identity()
    (root / "tests" / "test_new.py").write_text("")
    # A shard job and the aggregate must agree on the partition INCLUDING unpinned modules.
    assert verify.shard_identity() != first
    assert verify.shard_identity() == shard_plan.identity(shard_plan.resolve(root))


def test_the_pr_gate_matrix_uses_the_resolver_not_the_bare_list():
    gate = (verify.ROOT / ".github/workflows/pr-00-gate.yml").read_text()
    assert "shard_plan.resolve(" in gate
    assert "/src/shard_plan.py" in gate and "/tests/" in gate  # sparse checkout reaches both
    assert "json.loads(plan_path.read_text" not in gate
    detect = yaml.safe_load(gate)["jobs"]["detect"]
    assert detect["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert not any("create-github-app-token" in step.get("uses", "") for step in detect["steps"])


@pytest.mark.parametrize(
    "head_has_resolver", [False, True], ids=["missing-resolver", "stale-paths"]
)
def test_gate_detect_plans_the_ci_tree_with_base_resolver(tmp_path, head_has_resolver):
    import shard_plan

    common = [f"test_pin_{index}.py" for index in range(5)]
    head = tmp_path / "head"
    ci_tree = tmp_path / "merge"
    for root, name in ((head, "test_old.py"), (ci_tree, "test_renamed.py")):
        names = [*common, name]
        root.mkdir()
        _tree(root, [[f"tests/{name}"] for name in names], names)

    unpinned = ci_tree / "tests/with spaces/test_unpinned.py"
    unpinned.parent.mkdir()
    unpinned.write_text("def test_x():\n    pass\n")

    main_tip = tmp_path / "main_tip"
    stale_base = tmp_path / "stale_base"
    stale_base.mkdir()
    planner = pathlib.Path(shard_plan.__file__)
    # A stale PR's head and pull_request.base.sha can both predate src/shard_plan.py
    # (e.g. PRs #561, #1563, #1697); trusted refs/heads/main always carries the resolver.
    # No fixture runs code obtained from a PR ref.
    for root in [main_tip, head, stale_base] if head_has_resolver else [main_tip]:
        (root / "src").mkdir(parents=True)
        shutil.copyfile(planner, root / "src/shard_plan.py")

    gate = yaml.safe_load((verify.ROOT / ".github/workflows/pr-00-gate.yml").read_text())
    steps = gate["jobs"]["detect"]["steps"]
    refs = {
        "${{ github.event.pull_request.head.sha || github.sha }}": head,
        (
            "${{ (fromJSON(needs.resolve-pr.outputs.pull_request).base.ref == 'main' "
            "&& fromJSON(needs.resolve-pr.outputs.pull_request).base.sha) "
            "|| (github.ref == 'refs/heads/main' && github.sha) || 'refs/heads/main' }}"
        ): stale_base,
        "${{ github.ref == 'refs/heads/main' && github.sha || 'refs/heads/main' }}": main_tip,
        "${{ github.sha }}": ci_tree,
    }
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    checkouts = [
        step["with"] for step in steps if step.get("uses", "").startswith("actions/checkout@")
    ]
    for checkout in checkouts:
        source = refs[checkout["ref"]]
        target = workspace / checkout.get("path", ".")
        for pattern in checkout["sparse-checkout"].splitlines():
            path = pattern.strip("/")
            if (source / path).is_dir():
                shutil.copytree(source / path, target / path, dirs_exist_ok=True)
            elif (source / path).is_file():
                (target / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source / path, target / path)

    step = next(step for step in steps if step.get("id") == "python_ci_matrix")
    shim_bin = tmp_path / "bin"
    shim_bin.mkdir()
    (shim_bin / "python").symlink_to(sys.executable)
    output = tmp_path / "matrix.out"
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=workspace,
        # A caller's PYTHONPATH can otherwise hide the missing checkout module.
        env={
            "PATH": os.pathsep.join([str(shim_bin), os.defpath]),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr

    key, payload = output.read_text().split("=", 1)
    assert key == "matrix"
    shards = [shlex.split(row["pytest_args"]) for row in json.loads(payload)["include"]]
    assert shards == shard_plan.resolve(ci_tree)


def test_noncanonical_pin_spellings_are_rejected(tmp_path):
    import shard_plan

    _tree(tmp_path, [["tests/test_a.py"]], ["test_a.py"])
    for spelling in ("tests/./test_a.py", "tests//test_a.py"):
        with pytest.raises(ValueError, match="invalid or duplicate modules"):
            shard_plan.resolve(tmp_path, [[spelling], ["tests/test_b.py"]])


def test_the_receipt_names_the_plan_the_shard_executed(tmp_path, monkeypatch):
    root = _tree(tmp_path, [["tests/test_a.py"], ["tests/test_b.py"]], ["test_a.py", "test_b.py"])
    monkeypatch.setattr(verify, "ROOT", root)
    monkeypatch.setattr(verify, "COVERAGE", False)
    monkeypatch.setattr(node_test_inventory, "SUPPORTED_NODE_SUITES", ())
    executed = verify.shard_identity()

    def run_pytest_that_adds_a_module(**kwargs):
        # A module appears under tests/ while the shard runs.
        (root / "tests" / "test_added_mid_run.py").write_text("")
        return {
            "output": "1 passed in 1s",
            "returncode": 0,
            "verdicts": {},
            "skip_records": [],
            "test_inventory": [["a", "t"]],
            "collection_skip_records": [],
            "inventory_error": None,
            "summary": "1 passed",
            "failed": 0,
            "usage_error": False,
            "collected": 1,
            "node_suites": [],
        }

    monkeypatch.setattr(verify, "run_pytest", run_pytest_that_adds_a_module)
    code, _ = verify.run_pytest_shard("1/2", tmp_path / "evidence")
    assert code == 0
    receipt = json.loads((tmp_path / "evidence" / "shard-1.json").read_text())
    assert receipt["plan"] == executed
    assert verify.shard_identity() != executed  # the tree has moved on; the receipt has not


def test_the_resolved_plan_keeps_the_pinned_order_and_appends_unpinned_modules(tmp_path):
    # A `-n` run schedules by module order, so re-sorting a shard changes which tests share a
    # worker. Shard 5's open-file-limit tests failed in CI under a sorted order (2026-12-15).
    import shard_plan

    pins = [["tests/test_z.py", "tests/test_a.py"], ["tests/test_m.py"]]
    root = _tree(tmp_path, pins, ["test_a.py", "test_m.py", "test_z.py", "test_new.py"])
    plan = shard_plan.resolve(root)
    assert plan[0][:2] == ["tests/test_z.py", "tests/test_a.py"]
    assert plan[1][0] == "tests/test_m.py"
    assert "tests/test_new.py" in plan[shard_plan.hash_shard("tests/test_new.py", 2)]
    repo = pathlib.Path(__file__).resolve().parent.parent
    real = shard_plan.resolve(repo)
    pinned = json.loads((repo / "config/test-shards.json").read_text())["shards"]
    assert [shard[: len(pin)] for shard, pin in zip(real, pinned)] == pinned


_GATE_PYTEST_CONFTEST = pathlib.Path(__file__).resolve().parent / "conftest.py"


def _run_gate_list_pytest(
    tmp_path: pathlib.Path,
    *,
    existing: tuple[str, ...],
    missing: tuple[str, ...],
    cli_modules: tuple[str, ...] | None = None,
    pytest_args: str | None | object = ...,
    shards: dict | list | str | None = None,
) -> subprocess.CompletedProcess[str]:
    root = tmp_path / "tree"
    tests = root / "tests"
    tests.mkdir(parents=True)
    shutil.copy(_GATE_PYTEST_CONFTEST, tests / "conftest.py")
    for name in existing:
        (tests / name).write_text("def test_ok():\n    pass\n")
    if shards is not None:
        (root / "config").mkdir(parents=True, exist_ok=True)
        text = shards if isinstance(shards, str) else json.dumps(shards)
        (root / "config" / "test-shards.json").write_text(text)
    modules = cli_modules if cli_modules is not None else (*existing, *missing)
    paths = [f"tests/{name}" for name in modules]
    repo = pathlib.Path(__file__).resolve().parent.parent
    env = {
        **os.environ,
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_CEILING_DIRECTORIES": os.path.realpath(tmp_path),
        "ORCH_LOCAL_RUNTIME": str(tmp_path / "runtime"),
        "ORCH_STATE_DIR": str(tmp_path / "state"),
        "PYTHONPATH": os.pathsep.join([str(repo / "src"), str(repo)]),
    }
    if pytest_args is ...:
        env["PYTEST_ARGS"] = " ".join(shlex.quote(path) for path in paths)
    elif pytest_args is not None:
        env["PYTEST_ARGS"] = pytest_args
    else:
        env.pop("PYTEST_ARGS", None)
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *paths]
    return subprocess.run(
        cmd,
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_a_deleted_test_file_on_the_list_is_left_out(tmp_path):
    proc = _run_gate_list_pytest(
        tmp_path,
        existing=("test_present.py",),
        missing=("test_gone.py",),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "left out tests/test_gone.py" in proc.stdout + proc.stderr


def test_a_missing_file_without_the_list_still_fails(tmp_path):
    proc = _run_gate_list_pytest(
        tmp_path,
        existing=("test_present.py",),
        missing=("test_gone.py",),
        pytest_args=None,
    )
    assert proc.returncode == 4, proc.stdout + proc.stderr


def test_a_misspelled_name_beside_the_list_still_fails(tmp_path):
    proc = _run_gate_list_pytest(
        tmp_path,
        existing=("test_present.py",),
        missing=("test_gone.py",),
        cli_modules=("test_present.py", "test_typo.py"),
        pytest_args=shlex.quote("tests/test_present.py"),
    )
    assert proc.returncode == 4, proc.stdout + proc.stderr


def test_a_list_of_only_missing_files_still_fails(tmp_path):
    proc = _run_gate_list_pytest(
        tmp_path,
        existing=(),
        missing=("test_gone_a.py", "test_gone_b.py"),
    )
    assert proc.returncode == 4, proc.stdout + proc.stderr


def test_a_missing_file_that_main_still_lists_fails(tmp_path):
    missing = "test_gone.py"
    proc = _run_gate_list_pytest(
        tmp_path,
        existing=(),
        missing=(missing,),
        shards={"shards": [["tests/test_gone.py"]]},
    )
    assert proc.returncode == 4, proc.stdout + proc.stderr


@pytest.mark.parametrize(
    "shards",
    ["<<<<<<< HEAD\n{", [], {"shards": "x"}, {"shards": [1]}, {"untimed_modules": {"a": 1}}],
)
def test_an_unreadable_shard_list_changes_nothing(tmp_path, shards):
    """No file missing: the run passes. One missing: it fails as without the filter, never with a crash."""
    whole = _run_gate_list_pytest(
        tmp_path / "whole", existing=("test_present.py",), missing=(), shards=shards
    )
    assert whole.returncode == 0, whole.stdout + whole.stderr
    gone = _run_gate_list_pytest(
        tmp_path / "gone", existing=("test_present.py",), missing=("test_gone.py",), shards=shards
    )
    assert gone.returncode == 4, gone.stdout + gone.stderr
    assert "INTERNALERROR" not in gone.stdout + gone.stderr
