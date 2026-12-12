"""runtime-ac-checks: CI-collects evidence for every fleet repository (2026-12-12).

A merge-head failure is `confirmed` only when it reproduced AND CI's own record shows CI ran none of
the failing nodes. Orchestrator reads its declared shard list; every other repository reads the
junit CI published for the exact head (`ci_junit_collection`). Incomplete or unreadable evidence is
`unknown`, never confirms, and the arrival line counts it apart from zero.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import runtime_ac_gate as gate

REPO = "stranske/Fleet-Repo"
HEAD = "a" * 40
TARGET = f"{REPO}#7"

FAILING = {
    "id": "AC1-CMD",
    "type": "command",
    "command": "python -m pytest checks/test_acceptance.py::test_a",
    "status": "FAIL",
    "returncode": 1,
    "stdout_tail": "FAILED checks/test_acceptance.py::test_a - AssertionError: no\n1 failed in 0.1s",
}
PASSING = {**FAILING, "status": "PASS", "returncode": 0, "stdout_tail": "1 passed in 0.1s"}


def junit(*cases: tuple[str, str, str]) -> bytes:
    body = []
    for classname, name, outcome in cases:
        inner = {"skipped": "<skipped/>", "failed": "<failure/>"}.get(outcome, "")
        body.append(f'<testcase classname="{classname}" name="{name}">{inner}</testcase>')
    return (
        '<?xml version="1.0"?><testsuites><testsuite name="pytest">'
        + "".join(body)
        + "</testsuite></testsuites>"
    ).encode()


def artifact_zip(junit_bytes: bytes, per_file: dict | None = None, version: str = "3.13") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"runtimes/{version}/pytest-junit.xml", junit_bytes)
        if per_file is not None:
            zf.writestr(
                f"runtimes/{version}/pytest-collection.json",
                json.dumps({"complete": True, "per_file": per_file}),
            )
    return buf.getvalue()


PYTEST_STEP = {"name": "Pytest (unit tests with coverage)", "conclusion": "success"}


class FakeGh:
    """A recorded CI: runs on the head, their jobs, artifacts and artifact zips."""

    def __init__(self, runs, jobs, artifacts, zips):
        self.runs, self.jobs, self.artifacts, self.zips = runs, jobs, artifacts, zips
        self.calls: list[str] = []

    def __call__(self, path: str) -> bytes:
        self.calls.append(path)
        if "/actions/runs?" in path:
            return json.dumps({"total_count": len(self.runs), "workflow_runs": self.runs}).encode()
        if path.endswith("/zip"):
            return self.zips[int(path.split("/")[-2])]
        run_id = int(path.split("/actions/runs/")[1].split("/")[0])
        if "/jobs" in path:
            jobs = self.jobs.get(run_id, [])
            return json.dumps({"total_count": len(jobs), "jobs": jobs}).encode()
        arts = self.artifacts.get(run_id, [])
        return json.dumps({"total_count": len(arts), "artifacts": arts}).encode()


def gate_ci(junit_bytes: bytes, *, per_file=None, versions=("3.13",), attempt=2, extra_jobs=()):
    runs = [{"id": 1, "head_sha": HEAD, "conclusion": "success", "run_attempt": attempt}]
    jobs = [{"name": f"Python CI / python {v}", "steps": [PYTEST_STEP]} for v in versions] + list(
        extra_jobs
    )
    artifacts = [
        {"id": 100 + i, "name": f"gate-coverage-{v}-{attempt}", "size_in_bytes": 1000}
        for i, v in enumerate(versions)
    ]
    zips = {100 + i: artifact_zip(junit_bytes, per_file, v) for i, v in enumerate(versions)}
    return FakeGh(runs, {1: jobs}, {1: artifacts}, zips)


class JunitParsingTests(unittest.TestCase):
    def test_outcomes(self):
        cases = gate._junit_cases(
            junit(("tests.test_x", "test_a", "passed"), ("tests.test_x", "test_b", "skipped"))
        )
        self.assertEqual(
            cases, {("tests.test_x", "test_a"): "passed", ("tests.test_x", "test_b"): "skipped"}
        )

    def test_entity_declarations_are_refused_before_parsing(self):
        bomb = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><testsuites/>'
        self.assertIsNone(gate._junit_cases(bomb))

    def test_node_address_matches_pytest_junit_mangling(self):
        self.assertEqual(
            gate._junit_address("tests/a/test_x.py::TestA::test_b[1/2::x]"),
            ("tests.a.test_x.TestA", "test_b[1/2::x]"),
        )
        self.assertEqual(gate._junit_address("test_top.py::test_c"), ("test_top", "test_c"))

    def test_outcome_merge_prefers_failure_then_pass(self):
        self.assertEqual(gate._merge_outcome("skipped", "passed"), "passed")
        self.assertEqual(gate._merge_outcome("passed", "failed"), "failed")


class CollectorTests(unittest.TestCase):
    def collect(self, gh):
        with patch.dict(os.environ, {gate.CI_JUNIT_FLAG: "1"}):
            return gate.ci_junit_collection(REPO, HEAD, gh=gh)

    def test_complete_evidence_unions_every_python_job(self):
        gh = gate_ci(
            junit(("tests.test_x", "test_a", "passed")),
            per_file={"tests/test_x.py": 1},
            versions=("3.13", "3.14"),
        )
        got = self.collect(gh)
        self.assertEqual(got["source"], "ci_junit")
        self.assertEqual(got["junits"], 2)
        self.assertEqual(got["cases"], {("tests.test_x", "test_a"): "passed"})
        self.assertEqual(got["files"], {"tests/test_x.py"})
        self.assertEqual(got["runs"], [1])

    def test_a_test_job_without_a_python_version_makes_it_unknown(self):
        smoke = {
            "name": "import + invariant tests",
            "steps": [{"name": "Run invariant tests", "conclusion": "success"}],
        }
        got = self.collect(gate_ci(junit(("tests.test_x", "test_a", "passed")), extra_jobs=[smoke]))
        self.assertIsNone(got["source"])
        self.assertIn("publishes no junit", got["unknown"])

    def test_a_python_job_without_its_artifact_makes_it_unknown(self):
        gh = gate_ci(junit(("tests.test_x", "test_a", "passed")), versions=("3.13", "3.14"))
        gh.artifacts[1] = gh.artifacts[1][:1]
        got = self.collect(gh)
        self.assertIsNone(got["source"])
        self.assertIn("without a junit artifact for python 3.14", got["unknown"])

    def test_an_earlier_attempts_artifact_does_not_count(self):
        gh = gate_ci(junit(("tests.test_x", "test_a", "passed")))
        gh.artifacts[1][0]["name"] = "gate-coverage-3.13-1"  # run_attempt is 2
        self.assertIsNone(self.collect(gh)["source"])

    def test_no_test_run_on_the_head_is_unknown_not_uncollected(self):
        gh = gate_ci(junit(("tests.test_x", "test_a", "passed")))
        gh.jobs[1] = [{"name": "lint", "steps": [{"name": "ruff", "conclusion": "success"}]}]
        got = self.collect(gh)
        self.assertIsNone(got["source"])
        self.assertIn("no CI test run", got["unknown"])

    def test_skipped_test_steps_and_failed_runs_are_not_read(self):
        gh = gate_ci(junit(("tests.test_x", "test_a", "passed")))
        gh.runs.append({"id": 2, "head_sha": HEAD, "conclusion": "failure", "run_attempt": 1})
        gh.jobs[1].append(
            {"name": "docs tests", "steps": [{"name": "Run tests", "conclusion": "skipped"}]}
        )
        self.assertEqual(self.collect(gh)["source"], "ci_junit")
        self.assertFalse(any("/runs/2/" in c for c in gh.calls))

    def test_preparation_steps_are_not_test_runs(self):
        lint = {
            "name": "test-quality",
            "steps": [
                {"name": "Install test-quality dependencies", "conclusion": "success"},
                {"name": "Check test quality and secret diff", "conclusion": "success"},
            ],
        }
        scripts = {
            "name": "github scripts tests",
            "steps": [
                {"name": "Detect optional script test suites", "conclusion": "success"},
                {"name": "Run pytest tests/workflows/github_scripts", "conclusion": "skipped"},
            ],
        }
        gh = gate_ci(junit(("tests.test_x", "test_a", "passed")), extra_jobs=[lint, scripts])
        self.assertEqual(self.collect(gh)["source"], "ci_junit")
        for name in (
            "Run PostgreSQL integration tests",
            "Run golden tutorial tests",
            "Smoke test container",
        ):
            job = {"name": "integration", "steps": [{"name": name, "conclusion": "success"}]}
            gh = gate_ci(junit(("tests.test_x", "test_a", "passed")), extra_jobs=[job])
            self.assertIsNone(self.collect(gh)["source"], name)

    def test_kill_switch_and_errors_are_unknown(self):
        with patch.dict(os.environ, {gate.CI_JUNIT_FLAG: "0"}):
            self.assertIsNone(gate.ci_junit_collection(REPO, HEAD, gh=lambda p: b"")["source"])

        def boom(path):
            raise RuntimeError("rate limited")

        got = self.collect(boom)
        self.assertIsNone(got["source"])
        self.assertIn("rate limited", got["unknown"])


class HeadFailureFleetTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.wt = Path(scratch.name)
        for rel in ("checks/test_acceptance.py", "tests/test_x.py", "tests/test_y.py"):
            (self.wt / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.wt / rel).write_text("def test_a():\n    assert 0\n")
        self.reads: list[tuple[str, str]] = []

    def failure(self, evidence, row=FAILING, again=FAILING):
        def reader(repo, head):
            self.reads.append((repo, head))
            return evidence

        return gate._head_failure(
            {"check_results": [row]},
            self.wt,
            target=TARGET,
            head=HEAD,
            rerun=lambda ids: {"check_results": [again]},
            ci_reader=reader,
        )

    def evidence(self, *cases, files=None):
        return {
            "source": "ci_junit",
            "cases": {(c, n): o for c, n, o in cases},
            "files": files,
            "runs": [1],
            "junits": 1,
        }

    CI_RAN = ("tests.test_x", "test_a", "passed")

    def test_a_node_ci_never_ran_is_confirmed(self):
        hf = self.failure(self.evidence(self.CI_RAN))
        self.assertEqual(self.reads, [(REPO, HEAD)])
        self.assertFalse(hf["ci_collected"])
        self.assertEqual(hf["ci_collection_source"], "ci_junit")
        self.assertEqual(hf["ci_nodes"], {"checks/test_acceptance.py::test_a": "not_collected"})
        self.assertEqual(gate.head_failure_state(hf), "confirmed")
        self.assertEqual(gate.ci_failure_class(hf), "confirmed")

    def test_a_node_ci_ran_and_passed_is_ci_disagreeing(self):
        hf = self.failure(
            self.evidence(self.CI_RAN, ("checks.test_acceptance", "test_a", "passed"))
        )
        self.assertTrue(hf["ci_collected"])
        self.assertEqual(gate.head_failure_state(hf), "ci_disagrees")

    def test_a_node_ci_skipped_is_neither(self):
        hf = self.failure(
            self.evidence(self.CI_RAN, ("checks.test_acceptance", "test_a", "skipped"))
        )
        self.assertIsNone(hf["ci_collected"])
        self.assertEqual(gate.ci_failure_class(hf), "unconfirmed")

    def test_a_node_whose_file_ci_ran_is_not_proof_of_exclusion(self):
        hf = self.failure(
            self.evidence(self.CI_RAN, ("checks.test_acceptance", "test_other", "passed"))
        )
        self.assertEqual(hf["ci_nodes"], {"checks/test_acceptance.py::test_a": "file_collected"})
        self.assertEqual(gate.head_failure_state(hf), "unconfirmed")
        hf = self.failure(
            self.evidence(self.CI_RAN, files={"checks/test_acceptance.py", "tests/test_x.py"})
        )
        self.assertEqual(gate.head_failure_state(hf), "unconfirmed")

    def test_cases_that_do_not_map_onto_the_checkout_prove_nothing(self):
        hf = self.failure(self.evidence(("app.tests.test_x", "test_a", "passed")))
        self.assertIsNone(hf["ci_evidence"])
        self.assertIn("do not map", hf["ci_unknown"])
        self.assertEqual(gate.ci_failure_class(hf), "unknown")

    def test_unknown_evidence_is_counted_apart_and_never_confirms(self):
        hf = self.failure(
            {"source": None, "unknown": "no CI test run on this head published a junit"}
        )
        self.assertIsNone(hf["ci_collected"])
        self.assertEqual(gate.head_failure_state(hf), "unconfirmed")
        self.assertEqual(gate.ci_failure_class(hf), "unknown")
        self.assertIn("published a junit", hf["ci_unknown"])

    def test_ci_is_not_read_unless_the_failure_reproduced(self):
        hf = self.failure(self.evidence(self.CI_RAN), again=PASSING)
        self.assertEqual(self.reads, [])
        self.assertEqual(gate.head_failure_state(hf), "flaky")
        self.assertEqual(gate.ci_failure_class(hf), "unconfirmed")

    def test_a_node_outside_the_checkout_is_unconfirmed_not_unknown(self):
        (self.wt / "checks" / "test_acceptance.py").unlink()
        hf = self.failure(self.evidence(self.CI_RAN))
        self.assertEqual(self.reads, [])
        self.assertEqual(gate.ci_failure_class(hf), "unconfirmed")

    def test_end_to_end_with_the_real_collector(self):
        gh = gate_ci(junit(self.CI_RAN), per_file={"tests/test_x.py": 1})
        with patch.dict(os.environ, {gate.CI_JUNIT_FLAG: "1"}):
            hf = gate._head_failure(
                {"check_results": [FAILING]},
                self.wt,
                target=TARGET,
                head=HEAD,
                rerun=lambda ids: {"check_results": [FAILING]},
                ci_reader=lambda repo, head: gate.ci_junit_collection(repo, head, gh=gh),
            )
        self.assertEqual(gate.head_failure_state(hf), "confirmed")
        self.assertEqual(hf["ci_runs"], [1])


class ArrivalLineTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.env = {"ORCH_STATE_DIR": scratch.name}

    def write(self, target, head, record):
        path = gate.premerge_path(target, head, self.env)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"target": target, "head": head, "started_at": 100, **record}))

    def test_per_repo_counts_split_unknown_from_unconfirmed(self):
        unknown_hf = {
            "reproduced": True,
            "failing_nodes": ["t.py::a"],
            "ci_collected": None,
            "ci_collection_source": None,
            "ci_evidence": None,
            "ci_unknown": "run 1 job 'smoke' ran tests and publishes no junit",
        }
        flaky_hf = {"reproduced": False, "failing_nodes": ["t.py::a"]}
        self.write("stranske/A#1", "1" * 40, {"state": "pass"})
        self.write("stranske/A#2", "2" * 40, {"state": "confirmed", "issue": "stranske/A#9"})
        self.write(
            "stranske/B#1", "3" * 40, {"state": "failed_unconfirmed", "head_failure": unknown_hf}
        )
        self.write(
            "stranske/B#2", "4" * 40, {"state": "failed_unconfirmed", "head_failure": flaky_hf}
        )
        self.write("stranske/B#3", "5" * 40, {"state": "not_applicable"})
        rep = gate.premerge_report(env=self.env, arms={})
        self.assertEqual(rep["failures"], {"confirmed": 1, "unconfirmed": 1, "unknown": 1})
        self.assertEqual(
            rep["by_repo"]["stranske/B"],
            {"checked": 2, "confirmed": 0, "unconfirmed": 1, "unknown": 1},
        )
        line = gate.format_premerge_report(rep)
        self.assertIn("failed unconfirmed 1, failed with CI collection unknown 1", line)
        self.assertIn(
            "by repo (confirmed/unconfirmed/unknown of checked): A 1/0/0 of 2, B 0/1/1 of 2", line
        )
        lines = gate.format_premerge_by_repo(rep, repos=["stranske/C"])
        self.assertIn(
            "pre-merge stranske/C: merge-head failures confirmed 0, unconfirmed 0, CI collection "
            "unknown 0 of 0 merge heads checked",
            lines,
        )
        self.assertEqual(len(lines), 3)

    def test_nothing_checked_says_so(self):
        line = gate.format_premerge_report(gate.premerge_report(env=self.env, arms={}))
        self.assertIn("by repo: no merge head checked yet", line)
        self.assertIn("failed with CI collection unknown 0", line)


if __name__ == "__main__":
    unittest.main()
