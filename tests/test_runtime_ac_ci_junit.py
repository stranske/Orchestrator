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
MAIN_SHA = "b" * 40
MERGE_SHA = "d" * 40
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


def artifact_zip(
    junit_bytes: bytes,
    per_file: dict | None = None,
    version: str = "3.13",
    *,
    tested_sha: str | None = MERGE_SHA,
    resources_body: bytes | object | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        prefix = f"runtimes/{version}/"
        zf.writestr(f"{prefix}pytest-junit.xml", junit_bytes)
        if per_file is not None:
            zf.writestr(
                f"{prefix}pytest-collection.json",
                json.dumps({"complete": True, "per_file": per_file}),
            )
        if resources_body is not None:
            payload = (
                resources_body
                if isinstance(resources_body, bytes)
                else json.dumps(resources_body).encode()
            )
            zf.writestr(f"{prefix}pytest-resources.json", payload)
        elif tested_sha is not None:
            zf.writestr(
                f"{prefix}pytest-resources.json",
                json.dumps({"context": {"tested_sha": tested_sha}, "status": "COMPLETE"}),
            )
    return buf.getvalue()


PYTEST_STEP = {"name": "Pytest (unit tests with coverage)", "conclusion": "success"}


def merge_test_github(
    *,
    merge_sha: str = MERGE_SHA,
    main_sha: str = MAIN_SHA,
    compare_files: list[dict] | None = None,
    compare_body: dict | None = None,
) -> tuple[dict[str, dict], dict[str, dict]]:
    commits = {
        merge_sha: {
            "sha": merge_sha,
            "parents": [{"sha": main_sha}, {"sha": HEAD}],
        }
    }
    key = f"{HEAD}...{main_sha}"
    if compare_body is not None:
        compares = {key: compare_body}
    else:
        compares = {key: {"files": compare_files if compare_files is not None else []}}
    return commits, compares


class FakeGh:
    """A recorded CI: runs on the head, their jobs, artifacts and artifact zips."""

    def __init__(self, runs, jobs, artifacts, zips, logs=None, commits=None, compares=None):
        self.runs, self.jobs, self.artifacts, self.zips = runs, jobs, artifacts, zips
        self.logs = logs or {}
        self.commits = commits or {}
        self.compares = compares or {}
        self.calls: list[str] = []

    def __call__(self, path: str) -> bytes:
        self.calls.append(path)
        if "/git/commits/" in path:
            sha = path.split("/git/commits/")[-1].split("?")[0]
            return json.dumps(self.commits[sha]).encode()
        if "/compare/" in path:
            key = path.split("/compare/")[-1]
            return json.dumps(self.compares[key]).encode()
        if "/actions/jobs/" in path and path.endswith("/logs"):
            return self.logs[int(path.split("/")[-2])]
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


def gate_ci(
    junit_bytes: bytes,
    *,
    per_file=None,
    versions=("3.13",),
    attempt=2,
    extra_jobs=(),
    tested_sha=MERGE_SHA,
    version_zip_kwargs: dict[str, dict] | None = None,
    compare_files: list[dict] | None = None,
    compare_body: dict | None = None,
):
    runs = [{"id": 1, "head_sha": HEAD, "conclusion": "success", "run_attempt": attempt}]
    commits, compares = (
        ({}, {})
        if tested_sha == HEAD
        else merge_test_github(
            merge_sha=tested_sha,
            compare_files=compare_files,
            compare_body=compare_body,
        )
    )
    jobs = [{"name": f"Python CI / python {v}", "steps": [PYTEST_STEP]} for v in versions] + list(
        extra_jobs
    )
    artifacts = [
        {"id": 100 + i, "name": f"gate-coverage-{v}-{attempt}", "size_in_bytes": 1000}
        for i, v in enumerate(versions)
    ]
    zips = {}
    for i, v in enumerate(versions):
        kwargs: dict = {"tested_sha": tested_sha}
        if version_zip_kwargs and v in version_zip_kwargs:
            kwargs = {**kwargs, **version_zip_kwargs[v]}
        zips[100 + i] = artifact_zip(junit_bytes, per_file, v, **kwargs)
    return FakeGh(runs, {1: jobs}, {1: artifacts}, zips, commits=commits, compares=compares)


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

    def test_attested_tested_sha_accepts_only_valid_object_names(self):
        self.assertEqual(gate._attested_tested_sha(HEAD.upper()), HEAD)
        for bad in (None, 1, "", "z" * 40, "a" * 39, "a" * 41, "g" * 40):
            self.assertIsNone(gate._attested_tested_sha(bad), repr(bad))


def _collect_ci_junit(gh):
    with patch.dict(os.environ, {gate.CI_JUNIT_FLAG: "1"}):
        return gate.ci_junit_collection(REPO, HEAD, gh=gh)


# Issue #2364 names these at module scope (`path::test_*`); unittest class methods do not collect.
def test_a_test_merge_of_the_head_is_ci_evidence():
    got = _collect_ci_junit(
        gate_ci(junit(("tests.test_x", "test_a", "passed")), per_file={"tests/test_x.py": 1})
    )
    assert got["source"] == "ci_junit"


def test_a_test_merge_is_unknown_when_main_changed_test_collection():
    gh = gate_ci(
        junit(("tests.test_x", "test_a", "passed")),
        per_file={"tests/test_x.py": 1},
        compare_files=[{"filename": "tests/conftest.py"}],
    )
    got = _collect_ci_junit(gh)
    assert got["source"] is None
    assert "tests/conftest.py" in got["unknown"]


def test_compare_without_list_files_is_unknown():
    for compare_body in ({"files": None}, {}, {"files": False}, {"files": {"filename": "x"}}):
        gh = gate_ci(
            junit(("tests.test_x", "test_a", "passed")),
            per_file={"tests/test_x.py": 1},
            compare_body=compare_body,
        )
        got = _collect_ci_junit(gh)
        assert got["source"] is None
        assert "unreadable" in got["unknown"]


def test_a_commit_that_is_no_merge_of_the_head_is_unknown():
    wrong = "c" * 40
    gh = gate_ci(
        junit(("tests.test_x", "test_a", "passed")),
        per_file={"tests/test_x.py": 1},
        tested_sha=wrong,
    )
    gh.commits[wrong] = {"sha": wrong, "parents": [{"sha": MAIN_SHA}]}
    got = _collect_ci_junit(gh)
    assert got["source"] is None
    assert "differs from requested head" in got["unknown"]


class CollectorTests(unittest.TestCase):
    def collect(self, gh):
        return _collect_ci_junit(gh)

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

    def test_tested_sha_mismatch_returns_unknown_not_ci_junit(self):
        other = "c" * 40
        gh = gate_ci(
            junit(("tests.test_x", "test_a", "passed")),
            per_file={"tests/test_x.py": 1},
            tested_sha=other,
        )
        gh.commits[other] = {
            "sha": other,
            "parents": [{"sha": MAIN_SHA}, {"sha": "f" * 40}],
        }
        got = self.collect(gh)
        self.assertIsNone(got["source"])
        self.assertIn("differs from requested head", got["unknown"])
        self.assertIn(other, got["unknown"])

    def test_tested_sha_equal_to_head_still_accepts_evidence(self):
        got = self.collect(
            gate_ci(
                junit(("tests.test_x", "test_a", "passed")),
                per_file={"tests/test_x.py": 1},
                tested_sha=HEAD,
            )
        )
        self.assertEqual(got["source"], "ci_junit")

    def test_missing_tested_sha_attestation_is_unknown(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "runtimes/3.13/pytest-junit.xml", junit(("tests.test_x", "test_a", "passed"))
            )
        gh = FakeGh(
            [{"id": 1, "head_sha": HEAD, "conclusion": "success", "run_attempt": 2}],
            {1: [{"name": "Python CI / python 3.13", "steps": [PYTEST_STEP]}]},
            {1: [{"id": 100, "name": "gate-coverage-3.13-2", "size_in_bytes": 1000}]},
            {100: buf.getvalue()},
        )
        got = self.collect(gh)
        self.assertIsNone(got["source"])
        self.assertIn("does not attest tested_sha", got["unknown"])

    def test_a_later_python_artifact_missing_attestation_is_unknown(self):
        gh = gate_ci(
            junit(("tests.test_x", "test_a", "passed")),
            per_file={"tests/test_x.py": 1},
            versions=("3.13", "3.14"),
            version_zip_kwargs={"3.14": {"tested_sha": None}},
        )
        got = self.collect(gh)
        self.assertIsNone(got["source"])
        self.assertIn("gate-coverage-3.14", got["unknown"])
        self.assertIn("does not attest tested_sha", got["unknown"])

    def test_a_later_python_artifact_mismatched_attestation_is_unknown(self):
        other = "c" * 40
        gh = gate_ci(
            junit(("tests.test_x", "test_a", "passed")),
            per_file={"tests/test_x.py": 1},
            versions=("3.13", "3.14"),
            version_zip_kwargs={"3.14": {"tested_sha": other}},
        )
        gh.commits[other] = {
            "sha": other,
            "parents": [{"sha": MAIN_SHA}, {"sha": "f" * 40}],
        }
        got = self.collect(gh)
        self.assertIsNone(got["source"])
        self.assertIn("gate-coverage-3.14", got["unknown"])
        self.assertIn("differs from requested head", got["unknown"])

    def test_malformed_resources_receipt_is_unknown(self):
        gh = gate_ci(
            junit(("tests.test_x", "test_a", "passed")),
            version_zip_kwargs={"3.13": {"resources_body": b"not-json", "tested_sha": None}},
        )
        got = self.collect(gh)
        self.assertIsNone(got["source"])
        self.assertIn("does not attest tested_sha", got["unknown"])

    def test_invalid_attested_sha_in_receipt_is_unknown(self):
        gh = gate_ci(
            junit(("tests.test_x", "test_a", "passed")),
            version_zip_kwargs={
                "3.13": {
                    "resources_body": {"context": {"tested_sha": "g" * 40}, "status": "COMPLETE"},
                    "tested_sha": None,
                }
            },
        )
        got = self.collect(gh)
        self.assertIsNone(got["source"])
        self.assertIn("does not attest tested_sha", got["unknown"])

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


# ------------------------------------------------------------- job-log evidence (2026-12-13)
#
# Trimmed from real fleet logs: Pension-Data#1120 `postgres-integration` (progress lines with a
# wrapped continuation, -q) and Travel-Plan-Permission#1826 `Orchestration Tests (LangGraph)` (-v).

T = "2026-12-13T05:24:25.3182061Z "
PENSION_LOG = "\n".join(
    T + line
    for line in (
        "##[group]Run uv run pytest -q --no-cov \\",
        "============================= test session starts ==============================",
        "rootdir: /home/runner/work/Fleet-Repo/Fleet-Repo",
        "collected 100 items",
        "",
        "tests/test_x.py ..                                                       [  2%]",
        "tests/test_y.py " + "." * 56 + " [ 58%]",
        "." * 42 + " " * 31 + "[100%]",
        "",
        "============================= 100 passed in 1.69s ==============================",
    )
).encode()
VERBOSE_LOG = "\n".join(
    T + line
    for line in (
        "\x1b[36;1mpytest \\\x1b[0m",
        "rootdir: /home/runner/work/Fleet-Repo/Fleet-Repo",
        "collecting ... collected 2 items",
        "tests/test_x.py::test_a PASSED [ 50%]",
        "tests/test_y.py::TestY::test_b[1-2] SKIPPED (no db) [100%]",
        "============================== 1 passed, 1 skipped in 1.78s ===============================",
    )
).encode()
QUIET_LOG = (
    T + "##[group]Run pytest tests/test_invariants.py -q\n" + T + "8 passed in 1.02s\n"
).encode()
# Uncaptured stdout between file progress lines (capsys.disabled / --capture=sys): the filename
# line is not CI_LOG_FILE_LINE, and the next continuation must not attribute to the prior file.
INTERRUPTED_PROGRESS_LOG = "\n".join(
    (
        "rootdir: /home/runner/work/Fleet-Repo/Fleet-Repo",
        "collected 4 items",
        "",
        "tests/test_a.py ..                                                       [ 50%]",
        "tests/test_b.py uncaptured output before first test finishes",
        "..                                                                         [100%]",
        "",
        "============================== 4 passed in 1.00s ===============================",
    )
).encode()


def read_log(log: bytes, steps: int = 1):
    return gate._job_log_collection(log, repo_name="Fleet-Repo", test_steps=steps)


class JobLogTests(unittest.TestCase):
    def test_progress_lines_and_their_continuations_name_every_file(self):
        got = read_log(PENSION_LOG)
        self.assertEqual(got["files"], {"tests/test_x.py": "passed", "tests/test_y.py": "passed"})
        self.assertEqual(got["cases"], {})
        self.assertEqual(got["sessions"], 1)

    def test_uncaptured_output_between_file_lines_yields_unknown_not_false_complete(self):
        self.assertIsNone(read_log(INTERRUPTED_PROGRESS_LOG))

    def test_verbose_lines_name_every_node(self):
        got = read_log(VERBOSE_LOG)
        self.assertEqual(
            got["cases"],
            {
                ("tests.test_x", "test_a"): "passed",
                ("tests.test_y.TestY", "test_b[1-2]"): "skipped",
            },
        )

    def test_a_quiet_run_names_no_file_and_proves_nothing(self):
        self.assertIsNone(read_log(QUIET_LOG))

    def test_a_count_short_of_the_header_proves_nothing(self):
        self.assertIsNone(
            read_log(PENSION_LOG.replace(b"collected 100 items", b"collected 101 items"))
        )
        cut = PENSION_LOG.split(b"\n")
        self.assertIsNone(read_log(b"\n".join(cut[:-1])))  # no summary: the session never ended

    def test_deselection_counts_the_selected_tests(self):
        log = PENSION_LOG.replace(
            b"collected 100 items", b"collected 140 items / 40 deselected / 100 selected"
        )
        self.assertIsNotNone(read_log(log))

    def test_another_rootdir_proves_nothing(self):
        self.assertIsNone(
            read_log(PENSION_LOG.replace(b"Fleet-Repo/Fleet-Repo", b"Fleet-Repo/sub"))
        )

    def test_absent_rootdir_proves_nothing(self):
        stripped = b"\n".join(line for line in PENSION_LOG.splitlines() if b"rootdir:" not in line)
        self.assertIsNone(read_log(stripped))
        second_missing = (
            PENSION_LOG
            + b"\n"
            + b"\n".join(line for line in VERBOSE_LOG.splitlines() if b"rootdir:" not in line)
        )
        self.assertIsNone(read_log(second_missing, steps=2))

    def test_fewer_complete_sessions_than_test_steps_proves_nothing(self):
        self.assertIsNone(read_log(PENSION_LOG, steps=2))
        self.assertEqual(read_log(PENSION_LOG + b"\n" + VERBOSE_LOG, steps=2)["sessions"], 2)

    def test_xdist_verbose_lines_count(self):
        log = "\n".join(
            (
                "rootdir: /home/runner/work/Fleet-Repo/Fleet-Repo",
                "4 workers [2 items]",
                "[gw0] [ 50%] PASSED tests/test_x.py::test_a",
                "[gw1] [100%] FAILED tests/test_y.py::test_b",
                "========== 1 failed, 1 passed in 3.00s ==========",
            )
        ).encode()
        self.assertEqual(
            read_log(log)["files"], {"tests/test_x.py": "passed", "tests/test_y.py": "failed"}
        )

    def test_xdist_parameter_id_containing_spaces_is_not_truncated(self):
        log = "\n".join(
            (
                "rootdir: /home/runner/work/Fleet-Repo/Fleet-Repo",
                "4 workers [2 items]",
                "[gw0] [ 50%] PASSED tests/test_x.py::test_a[alpha beta]",
                "[gw1] [100%] SKIPPED tests/test_y.py::TestY::test_b[one two three]",
                "========== 1 passed, 1 skipped in 3.00s ==========",
            )
        ).encode()
        got = read_log(log)
        self.assertIsNotNone(got)
        self.assertEqual(
            got["nodes"],
            {
                "tests/test_x.py::test_a[alpha beta]": "passed",
                "tests/test_y.py::TestY::test_b[one two three]": "skipped",
            },
        )
        self.assertEqual(
            got["cases"],
            {
                ("tests.test_x", "test_a[alpha beta]"): "passed",
                ("tests.test_y.TestY", "test_b[one two three]"): "skipped",
            },
        )


def log_ci(log: bytes, *, with_junit=True, steps=None):
    gh = gate_ci(junit(("tests.test_x", "test_a", "passed")))
    job = {
        "id": 900,
        "name": "Integration Tests",
        "steps": steps or [{"name": "Run golden tutorial tests", "conclusion": "success"}],
    }
    if with_junit:
        gh.jobs[1].append(job)
    else:
        gh.jobs[1] = [job]
        gh.artifacts[1] = []
    gh.logs[900] = log
    return gh


class CollectorJobLogTests(CollectorTests.__base__):
    def collect(self, gh, flag="1"):
        with patch.dict(os.environ, {gate.CI_JUNIT_FLAG: "1", gate.CI_LOG_FLAG: flag}):
            return gate.ci_junit_collection(REPO, HEAD, gh=gh)

    def test_a_test_job_without_junit_is_read_from_its_log(self):
        got = self.collect(log_ci(PENSION_LOG))
        self.assertEqual(got["source"], "ci_junit")
        self.assertEqual((got["junits"], got["logs"]), (1, 1))
        self.assertEqual(set(got["log_files"]), {"tests/test_x.py", "tests/test_y.py"})

    def test_a_log_alone_is_evidence(self):
        got = self.collect(log_ci(VERBOSE_LOG, with_junit=False))
        self.assertEqual((got["source"], got["junits"], got["logs"]), ("ci_junit", 0, 1))
        self.assertEqual(got["runs"], [1])

    def test_an_incomplete_log_is_unknown(self):
        got = self.collect(log_ci(QUIET_LOG))
        self.assertIsNone(got["source"])
        self.assertIn("no complete pytest report", got["unknown"])

    def test_a_second_test_step_without_its_session_is_unknown(self):
        steps = [
            {"name": "Run CLI integration test", "conclusion": "success"},
            {"name": "Run golden tutorial tests", "conclusion": "success"},
        ]
        self.assertIsNone(self.collect(log_ci(PENSION_LOG, steps=steps))["source"])

    def test_the_log_kill_switch_restores_unknown(self):
        gh = log_ci(PENSION_LOG)
        self.assertIsNone(self.collect(gh, flag="0")["source"])
        self.assertFalse(any(c.endswith("/logs") for c in gh.calls))

    def test_versioned_job_without_junit_is_covered_by_its_complete_log(self):
        gh = gate_ci(junit(("tests.test_x", "test_a", "passed")), versions=("3.13", "3.14"))
        gh.jobs[1][0]["id"] = 901
        gh.jobs[1][1]["id"] = 902
        gh.artifacts[1] = gh.artifacts[1][:1]  # 3.14 has no junit artifact
        gh.logs[902] = PENSION_LOG
        got = self.collect(gh)
        self.assertEqual(got["source"], "ci_junit")
        self.assertEqual((got["junits"], got["logs"]), (1, 1))
        self.assertEqual(set(got["log_files"]), {"tests/test_x.py", "tests/test_y.py"})
        # Only the uncovered version's job log is read; 3.13 already had its junit.
        self.assertFalse(any("/jobs/901/logs" in c for c in gh.calls))
        # Retaining test-step counts: a second test step on 3.14 with only 1 log session is unknown.
        gh.jobs[1][1]["steps"] = [
            PYTEST_STEP,
            {"name": "Run golden tutorial tests", "conclusion": "success"},
        ]
        self.assertIsNone(self.collect(gh)["source"])

    def test_same_version_artifact_shortfall_requires_complete_logs_for_all_candidates(self):
        gh = gate_ci(junit(("tests.test_x", "test_a", "passed")), versions=("3.13",))
        gh.jobs[1] = [
            {"id": 901, "name": "Python CI / python 3.13", "steps": [PYTEST_STEP]},
            {"id": 902, "name": "Integration / python 3.13", "steps": [PYTEST_STEP]},
        ]
        # Only 1 artifact for 3.13, 2 jobs for 3.13, no job-level artifact mapping:
        # one complete log + one incomplete log must stay unknown.
        gh.logs[901] = PENSION_LOG
        gh.logs[902] = QUIET_LOG
        got = self.collect(gh)
        self.assertIsNone(got["source"])
        self.assertIn("without a junit artifact for python 3.13", got["unknown"])
        # When every job that could be uncovered has a complete log, coverage succeeds.
        gh.logs[902] = VERBOSE_LOG
        got = self.collect(gh)
        self.assertEqual(got["source"], "ci_junit")
        self.assertEqual((got["junits"], got["logs"]), (1, 2))
        self.assertIn("tests/test_x.py::test_a", got["log_nodes"])


class LogVerdictTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.wt = Path(scratch.name)
        for rel in ("checks/test_acceptance.py", "tests/test_x.py", "tests/test_y.py"):
            (self.wt / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.wt / rel).write_text("def test_a():\n    assert 0\n")

    def verdict(self, node, log_files, cases=None, log_nodes=None):
        evidence = {
            "source": "ci_junit",
            "cases": cases or {},
            "files": set(),
            "log_files": log_files,
            "log_nodes": log_nodes or {},
        }
        return gate._ci_junit_verdict({node}, evidence, self.wt)

    def test_a_node_whose_file_ran_only_in_a_log_job_is_not_proof_of_exclusion(self):
        collected, reading = self.verdict("tests/test_y.py::test_q", {"tests/test_y.py": "passed"})
        self.assertIsNone(collected)
        self.assertEqual(reading, {"tests/test_y.py::test_q": "file_collected"})

    def test_a_node_no_job_ran_is_not_collected_on_log_evidence_alone(self):
        collected, reading = self.verdict(
            "checks/test_acceptance.py::test_a", {"tests/test_y.py": "passed"}
        )
        self.assertIs(collected, False)

    def test_log_files_outside_this_checkout_prove_nothing(self):
        collected, reading = self.verdict(
            "checks/test_acceptance.py::test_a", {"sub/tests/test_y.py": "passed"}
        )
        self.assertIsNone(collected)
        self.assertEqual(reading, {})

    def test_duplicate_checkout_suffixes_from_nested_invocation_are_unknown(self):
        nested = self.wt / "pkg" / "tests" / "test_y.py"
        nested.parent.mkdir(parents=True, exist_ok=True)
        nested.write_text("def test_a():\n    assert 0\n")
        collected, reading = self.verdict(
            "checks/test_acceptance.py::test_a",
            {"tests/test_y.py": "passed"},
            log_nodes={"tests/test_y.py::test_a": "passed"},
        )
        self.assertIsNone(collected)
        self.assertEqual(reading, {})

    def test_unique_nested_suffix_uses_same_canonical_file_for_nodes_and_files(self):
        nested = self.wt / "pkg" / "tests" / "test_nested.py"
        nested.parent.mkdir(parents=True, exist_ok=True)
        nested.write_text("def test_a():\n    assert 0\n")
        # A sibling directory ending in the same string ("my_tests") must not collide by component.
        other = self.wt / "my_tests" / "test_nested.py"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("def test_a():\n    assert 0\n")
        log_nodes = {"tests/test_nested.py::test_a[alpha beta]": "passed"}
        log_files = {"tests/test_nested.py": "passed"}
        collected, reading = self.verdict(
            "pkg/tests/test_nested.py::test_a[alpha beta]", log_files, log_nodes=log_nodes
        )
        self.assertIs(collected, True)
        self.assertEqual(reading, {"pkg/tests/test_nested.py::test_a[alpha beta]": "passed"})
        collected, reading = self.verdict(
            "pkg/tests/test_nested.py::test_other", log_files, log_nodes=log_nodes
        )
        self.assertIsNone(collected)
        self.assertEqual(reading, {"pkg/tests/test_nested.py::test_other": "file_collected"})
        collected, reading = self.verdict(
            "checks/test_acceptance.py::test_a", log_files, log_nodes=log_nodes
        )
        self.assertIs(collected, False)
        self.assertEqual(reading, {"checks/test_acceptance.py::test_a": "not_collected"})


class GhRetryTests(unittest.TestCase):
    def run_with(self, errors):
        import subprocess

        calls, sleeps = [], []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            if errors:
                stderr = errors.pop(0)
                raise subprocess.CalledProcessError(1, argv, stderr=stderr)
            return subprocess.CompletedProcess(argv, 0, stdout=b"ok")

        with patch.object(gate.subprocess, "run", fake_run):
            try:
                out = gate._gh_api_bytes("repos/x/y", sleep=sleeps.append)
            except subprocess.CalledProcessError:
                out = None
        return out, len(calls), sleeps

    def test_a_transient_answer_is_asked_again(self):
        self.assertEqual(self.run_with([b"gh: HTTP 502: Bad Gateway"]), (b"ok", 2, [2]))

    def test_a_missing_resource_is_not_retried(self):
        self.assertEqual(self.run_with([b"gh: Not Found (HTTP 404)"])[:2], (None, 1))

    def test_a_404_containing_reset_is_not_retried(self):
        self.assertEqual(
            self.run_with([b"gh: HTTP 404: Not Found (connection reset)"]),
            (None, 1, []),
        )

    def test_retries_are_bounded(self):
        self.assertEqual(self.run_with([b"HTTP 503"] * 5)[:2], (None, 3))
