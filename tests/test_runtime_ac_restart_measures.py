"""runtime-ac-checks restart, 2026-12-12 (owner decision, option A): the measures that misgraded it.

- the shadow run's head failure (rerun + what CI collects) and its one-word state;
- the main-tip check before a post-merge reopen (PAEM#2570: a FAIL true at its merge commit, already
  repaired on main);
- the renewal probe's truth source (`runtime_ac_gate.defect_audit`): "real" was the PRs whose named
  tests PASSED (2026-12-11, "real 7");
- a settlement closes only the hold it names, so a hold renewed on a miscount can be reopened.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import capabilities
import durability_sweep
import provision
import renewal_conditions
import runtime_ac
import runtime_ac_gate as gate

FAILING = {
    "id": "AC1-CMD",
    "type": "command",
    "command": "/wt/.venv/bin/python -m pytest -p no:cov checks/acceptance_x.py::test_a",
    "status": "FAIL",
    "returncode": 1,
    "stdout_tail": "FAILED checks/acceptance_x.py::test_a - AssertionError: no\n1 failed in 0.1s",
}
PASSING = {**FAILING, "status": "PASS", "returncode": 0, "stdout_tail": "1 passed in 0.1s"}


class HeadFailureTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.wt = Path(scratch.name)
        (self.wt / "checks").mkdir()
        (self.wt / "checks" / "acceptance_x.py").write_text("def test_a():\n    assert 0\n")
        (self.wt / "tests").mkdir()
        (self.wt / "tests" / "test_x.py").write_text("def test_a():\n    assert 0\n")

        self.target = "stranske/Orchestrator#5"
        workflows = self.wt / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text("run: python3 src/verify.py --pytest-shard 1/6")
        (workflows / "pr-00-gate.yml").write_text(
            'plan = Path("config/test-shards.json")\npytest_args: ${{ matrix.pytest_args }}'
        )
        config = self.wt / "config"
        config.mkdir()
        modules = ["tests/test_x.py"]
        for index in range(5):
            path = f"tests/test_shard_{index}.py"
            (self.wt / path).touch()
            modules.append(path)
        self.shards = config / "test-shards.json"
        self.shards.write_text(json.dumps({"shards": [[path] for path in modules]}))

    def failure(self, row, again):
        run = {"check_results": [row]}
        return gate._head_failure(
            run, self.wt, target=self.target, rerun=lambda ids: {"check_results": [again]}
        )

    def test_confirmed_needs_a_second_failure_on_nodes_ci_does_not_collect(self):
        hf = self.failure(FAILING, FAILING)
        self.assertEqual(hf["failing_nodes"], ["checks/acceptance_x.py::test_a"])
        self.assertTrue(hf["reproduced"])
        self.assertFalse(hf["ci_collected"])  # absent from every PR shard
        self.assertEqual(gate.head_failure_state(hf), "confirmed")
        self.assertEqual(
            hf["summary"], ["FAILED checks/acceptance_x.py::test_a - AssertionError: no"]
        )

    def test_the_resolver_based_gate_counts_an_unpinned_module_as_collected(self):
        # After registration-free sharding the Gate builds its matrix with shard_plan.resolve(),
        # not from `Path("config/test-shards.json")`; the head check must still recognise it.
        gate_file = self.wt / ".github" / "workflows" / "pr-00-gate.yml"
        gate_file.write_text(
            "shards = shard_plan.resolve(Path('.'))\npytest_args: ${{ matrix.pytest_args }}"
        )
        unpinned = self.wt / "tests/with spaces/test_unpinned_new.py"
        unpinned.parent.mkdir()
        unpinned.write_text("def test_n():\n    pass\n")
        modules = gate._head_ci_modules(self.wt, self.target)
        self.assertIsNotNone(modules)
        self.assertIn("tests/with spaces/test_unpinned_new.py", modules)
        self.assertIn("tests/test_x.py", modules)
        node = "tests/with spaces/test_unpinned_new.py::test_n"
        for failure_line in (f"FAILED {node} - AssertionError: no", f"{node} FAILED [100%]"):
            with self.subTest(failure_line=failure_line):
                row = {**FAILING, "stdout_tail": f"{failure_line}\n1 failed"}
                result = self.failure(row, row)
                self.assertEqual(result["failing_nodes"], [node])
                self.assertTrue(result["ci_collected"])
                self.assertEqual(gate.head_failure_state(result), "ci_disagrees")
        plan = gate.shard_plan.resolve(self.wt)
        for invalid in (
            "tests/../tests/test_x.py",
            "tests/./test_x.py",
            "tests/test_x.py",
            "tests/with spaces/test_missing.py",
        ):
            with self.subTest(invalid=invalid), patch.object(
                gate.shard_plan, "resolve", return_value=[[*plan[0], invalid], *plan[1:]]
            ):
                self.assertIsNone(gate._head_ci_modules(self.wt, self.target))

    def test_a_rerun_that_passes_is_flaky(self):
        self.assertEqual(gate.head_failure_state(self.failure(FAILING, PASSING)), "flaky")

    def test_a_node_ci_collects_is_the_machine_disagreeing_with_ci(self):
        row = {
            **FAILING,
            "command": "python -m pytest tests/test_x.py::test_a",
            "stdout_tail": "FAILED tests/test_x.py::test_a - KeyError\n1 failed",
        }
        self.assertEqual(gate.head_failure_state(self.failure(row, row)), "ci_disagrees")

    def test_no_assertion_failure_is_no_head_failure(self):
        collection_error = {**FAILING, "returncode": 2, "stdout_tail": "1 error during collection"}
        self.assertIsNone(self.failure(collection_error, collection_error))
        self.assertIsNone(self.failure(PASSING, PASSING))
        self.assertIsNone(gate.head_failure_state(None))

    def test_missing_node_file_does_not_prove_ci_exclusion(self):
        (self.wt / "checks" / "acceptance_x.py").unlink()
        self.assertEqual(gate.head_failure_state(self.failure(FAILING, FAILING)), "unconfirmed")

    def test_invalid_ci_collection_plan_does_not_prove_exclusion(self):
        self.shards.write_text("not a shard plan")
        self.assertEqual(gate.head_failure_state(self.failure(FAILING, FAILING)), "unconfirmed")

    def test_an_unrunnable_rerun_confirms_nothing(self):
        def broken(ids):
            raise RuntimeError("venv gone")

        hf = gate._head_failure({"check_results": [FAILING]}, self.wt, rerun=broken)
        self.assertIsNone(hf["reproduced"])
        self.assertEqual(gate.head_failure_state(hf), "unconfirmed")

    def test_a_rerun_with_different_failing_nodes_is_unconfirmed(self):
        other = {
            **FAILING,
            "stdout_tail": "FAILED checks/acceptance_x.py::test_b - AssertionError\n1 failed",
        }
        self.assertEqual(gate.head_failure_state(self.failure(FAILING, other)), "unconfirmed")

    def test_mixed_ci_collection_is_unconfirmed(self):
        row_checks = {
            **FAILING,
            "command": f"python -m pytest {self.wt}/checks/acceptance_x.py::test_a",
            "stdout_tail": "FAILED checks/acceptance_x.py::test_a - AssertionError\n1 failed",
        }
        row_tests = {
            **FAILING,
            "id": "AC2-CMD",
            "command": "python -m pytest tests/test_x.py::test_a",
            "stdout_tail": "FAILED tests/test_x.py::test_a - KeyError\n1 failed",
        }
        run = {"check_results": [row_checks, row_tests]}
        hf = gate._head_failure(
            run,
            self.wt,
            target=self.target,
            rerun=lambda ids: {"check_results": [row_checks, row_tests]},
        )
        self.assertIsNone(hf["ci_collected"])
        self.assertEqual(gate.head_failure_state(hf), "unconfirmed")

    def test_head_failure_on_reads_the_latest_observation_of_that_exact_head(self):
        hf = self.failure(FAILING, FAILING)
        events = [
            {
                "shadow_only": True,
                "gate_status": "executed",
                "target": "o/r#5",
                "observed_head_sha": "a" * 40,
                "created_ts": 10,
                "head_failure": None,
            },
            {
                "shadow_only": True,
                "gate_status": "executed",
                "target": "o/r#5",
                "observed_head_sha": "a" * 40,
                "created_ts": 20,
                "head_failure": hf,
            },
            {
                "shadow_only": True,
                "gate_status": "executed",
                "target": "o/r#5",
                "observed_head_sha": "b" * 40,
                "created_ts": 30,
                "head_failure": None,
            },
        ]
        self.assertEqual(
            gate.head_failure_on("o/r#5", "a" * 40, events=events)["state"], "confirmed"
        )
        self.assertIsNone(gate.head_failure_on("o/r#5", "b" * 40, events=events)["state"])
        self.assertIsNone(gate.head_failure_on("o/r#5", "c" * 40, events=events))


MERGE_FAILED = {
    "id": "AC1-CMD",
    "type": "command",
    "failing_nodes": ["checks/acceptance_x.py::test_a"],
}


class MainTipTests(unittest.TestCase):
    def check(self, row, failed=(MERGE_FAILED,)):
        with patch.object(gate, "_worktree_interpreter", return_value="python3"), patch.object(
            runtime_ac, "run_verification", return_value={"check_results": [row]}
        ) as run:
            got = gate.main_tip_check({"acceptance_criteria": []}, "/tip", list(failed))
        return got, run

    def test_the_tip_reproduces_superseded_or_unknown(self):
        self.assertEqual(self.check(FAILING)[0]["verdict"], "reproduces")
        got, run = self.check(PASSING)
        self.assertEqual(got["verdict"], "superseded")
        self.assertEqual(run.call_args.kwargs["check_ids"], ["AC1-CMD"])  # only the failing checks
        skipped = {**PASSING, "stdout_tail": "1 passed, 1 skipped"}
        self.assertEqual(self.check(skipped)[0]["verdict"], "unknown")

    def test_a_different_case_failing_on_the_tip_does_not_reproduce(self):
        path = "tests/test_delivery.py"
        spec = runtime_ac.author_issue_spec(
            "owner/repo#1", f"## Acceptance Criteria\n- Named test: `{path}`.\n"
        )
        check = spec["acceptance_criteria"][0]["checks"][0]
        with tempfile.TemporaryDirectory() as scratch:
            merge, tip = (Path(scratch) / stage for stage in ("merge", "tip"))
            for checkout, failing_case in ((merge, "A"), (tip, "B")):
                test_file = checkout / path
                test_file.parent.mkdir(parents=True)
                (checkout / ".venv").symlink_to(sys.prefix, target_is_directory=True)
                test_file.write_text(
                    "import pytest\n\n"
                    "@pytest.mark.parametrize('case', ['A', 'B'])\n"
                    "def test_delivery(case):\n"
                    f"    assert case != {failing_case!r}\n"
                )
            with patch.dict(os.environ, {gate.POST_MERGE_COMMANDS_FLAG: "1"}):
                recheck = gate.recheck_merged(spec, merge)
                self.assertEqual(recheck["result"], "FAIL", recheck["transcript"])
                failed = recheck["failed_checks"]
                got = gate.main_tip_check(spec, tip, failed)
                case_b = {**failed[0], "failing_nodes": [f"{path}::test_delivery[B]"]}
                same_case = gate.main_tip_check(spec, tip, [case_b])

        self.assertEqual(got["verdict"], "unknown")
        self.assertNotIn("reproduced_check_ids", got)
        self.assertEqual(failed[0]["failing_nodes"], [f"{path}::test_delivery[A]"])
        self.assertEqual(same_case["verdict"], "reproduces")
        self.assertEqual(same_case["reproduced_check_ids"], [check["id"]])

    def test_a_pytest_check_without_merge_nodes_cannot_reproduce(self):
        legacy = {"id": "AC1-CMD", "type": "command"}
        self.assertEqual(self.check(FAILING, failed=(legacy,))[0]["verdict"], "unknown")

    def test_mixed_failing_and_passing_checks_on_the_tip_are_unknown(self):
        fail = FAILING
        with patch.object(gate, "_worktree_interpreter", return_value="python3"), patch.object(
            runtime_ac,
            "run_verification",
            return_value={"check_results": [fail, {**PASSING, "id": "AC2-CMD"}]},
        ):
            got = gate.main_tip_check(
                {"acceptance_criteria": []},
                "/tip",
                [{"id": "AC1-CMD", "type": "command"}, {"id": "AC2-CMD", "type": "command"}],
            )
        self.assertEqual(got["verdict"], "unknown")

    def test_a_deliberate_break_is_not_rerun_on_another_commit(self):
        got, run = self.check(PASSING, failed=({"id": "AC1-BREAK", "type": "deliberate_break"},))
        self.assertEqual(got["verdict"], "unknown")
        run.assert_not_called()

    def test_sweep_main_tip_reads_the_default_branch_head(self):
        sha = "1" * 40
        failed = [{"id": "AC1-CMD", "type": "command"}]
        unread = durability_sweep._main_tip(
            "o/r", "o/r#2", sha, {}, failed, lambda a: (None, "down")
        )
        self.assertEqual(unread["verdict"], "unknown")

        tip = "2" * 40
        seen = []

        @contextlib.contextmanager
        def provider(target, head):
            seen.append(head)
            yield "/tip"

        with patch.object(provision, "temporary_exact_head_worktree", provider), patch.object(
            gate, "main_tip_check", return_value={"verdict": "superseded", "reason": None}
        ):
            got = durability_sweep._main_tip(
                "o/r", "o/r#2", sha, {}, failed, lambda a: ({"sha": tip}, None)
            )
        self.assertEqual((got["verdict"], got["sha"], seen), ("superseded", tip, [tip]))

    def test_when_merge_is_main_tip_failing_command_checks_still_rerun(self):
        sha = "1" * 40
        failed = [{"id": "AC1-CMD", "type": "command"}]
        seen = []

        @contextlib.contextmanager
        def provider(target, head):
            seen.append(head)
            yield "/tip"

        with patch.object(provision, "temporary_exact_head_worktree", provider), patch.object(
            gate, "main_tip_check", return_value={"verdict": "superseded", "reason": None}
        ) as check:
            got = durability_sweep._main_tip(
                "o/r", "o/r#2", sha, {}, failed, lambda a: ({"sha": sha}, None)
            )
        self.assertEqual((got["verdict"], seen), ("superseded", [sha]))
        check.assert_called_once()

    def test_non_command_fail_without_checks_stays_unknown_on_tip(self):
        sha = "1" * 40

        def gh(argv):
            self.fail(f"no check to rerun, unexpected tip lookup: {argv}")

        got = durability_sweep._main_tip("o/r", "o/r#2", sha, {}, None, gh)
        self.assertEqual(got["verdict"], "unknown")


def shadow(target, head, ts, *, hf=None, audit=None, evidence=()):
    return {
        "shadow_only": True,
        "gate_status": "executed",
        "target": target,
        "observed_head_sha": head,
        "created_ts": ts,
        "verifier_verdict": "FAIL" if hf else "PASS",
        "head_failure": hf,
        "false_fail_audit": audit,
        "audit_evidence": list(evidence),
        "spec_path": "",
    }


CONFIRMED = {
    "check_ids": ["AC1-CMD"],
    "commands": ["python -m pytest checks/acceptance_x.py::test_a"],
    "command_hashes": ["1" * 64],
    "failing_nodes": ["checks/acceptance_x.py::test_a"],
    "reproduced": True,
    "ci_collected": False,
    "ci_collection_source": "pr_shards",
    "summary": [],
}

REPAIR_PASS = {
    "id": "AC1-CMD",
    "type": "command",
    "status": "PASS",
    "returncode": 0,
    "clean_pass": True,
    "command": "python -m pytest checks/acceptance_x.py::test_a",
    "command_hash": "1" * 64,
    "failing_nodes": None,
}


class DefectAuditTests(unittest.TestCase):
    def audit(self, events, post_merge=()):
        return gate.defect_audit(
            since=0, now=10_000, events=list(events), post_merge=list(post_merge)
        )

    def test_passing_named_tests_are_not_real_defects(self):
        # The 2026-12-11 reading: seven PRs whose named tests PASSED read as "real 7".
        passing = {"command": "/wt/x/.venv/bin/python -m pytest t.py", "status": "PASS"}
        events = [
            shadow(f"o/r#{n}", "a" * 40, 100 + n, audit=False, evidence=[passing]) for n in range(7)
        ]
        got = self.audit(events)
        self.assertEqual((got["real"], got["false"]), (0, 0))
        summary = gate.shadow_summary(now=10_000, events=events)
        # What the old probe computed: audited - false.
        self.assertEqual(len(summary["audit_sample"]) - summary["false_fail_count"], 7)

    def test_post_merge_counts_only_a_fail_that_reproduces_on_main(self):
        rows = [
            {
                "issue": "o/r#1",
                "result": "FAIL",
                "main_tip": {
                    "verdict": "reproduces",
                    "sha": "a" * 40,
                    "reproduced_check_ids": ["AC1-CMD"],
                },
                "failed_checks": [{"id": "AC1-CMD", "type": "command"}],
                "created_ts": 5,
            },
            {
                "issue": "o/r#2",
                "result": "FAIL",
                "main_tip": {"verdict": "superseded"},
                "created_ts": 5,
            },
            {"issue": "o/r#3", "result": "FAIL", "created_ts": 5},
            {
                "issue": "o/r#4",
                "result": "FAIL",
                "created_ts": 5,
                "main_tip": {"verdict": "reproduces", "sha": "a" * 40},
            },
        ]
        got = self.audit([], rows)
        self.assertEqual(got["real_post_merge"], ["o/r#1"])
        self.assertEqual(got["superseded"], ["o/r#2"])
        self.assertEqual(got["post_merge_fail_unconfirmed"], ["o/r#3", "o/r#4"])

    def test_pre_merge_counts_a_confirmed_failure_once_a_later_head_passes_it(self):
        repaired = {
            **REPAIR_PASS,
            "command": "/wt/y/.venv/bin/python -m pytest checks/acceptance_x.py::test_a",
            "status": "PASS",
        }
        flaky = {**CONFIRMED, "reproduced": False}
        events = [
            shadow("o/r#5", "a" * 40, 100, hf=CONFIRMED),
            shadow("o/r#5", "b" * 40, 200, evidence=[repaired]),
            shadow("o/r#6", "a" * 40, 100, hf=CONFIRMED),  # never repaired
            shadow("o/r#7", "a" * 40, 100, hf=flaky),
            shadow("o/r#7", "b" * 40, 200, evidence=[repaired]),
        ]
        got = self.audit(events)
        self.assertEqual(got["real_pre_merge"], ["o/r#5"])
        self.assertEqual(got["head_failures"], {"confirmed": 2, "flaky": 1})

    def test_pre_merge_repair_can_be_the_merge_commit_recheck(self):
        events = [shadow("o/r#6", "a" * 40, 100, hf=CONFIRMED)]
        passed = [
            {
                "issue": "o/r#60",
                "pr": "o/r#6",
                "merge_sha": "b" * 40,
                "result": "PASS",
                "created_ts": 300,
                "check_evidence": [REPAIR_PASS],
            }
        ]
        got = self.audit(events, passed)
        self.assertEqual(got["real_pre_merge"], ["o/r#6"])
        before = [{"issue": "o/r#60", "result": "PASS", "created_ts": 50}]
        self.assertEqual(self.audit(events, before)["real"], 0)

    def test_a_named_test_graded_fail_on_passing_output_is_a_false_fail(self):
        events = [shadow("o/r#9", "a" * 40, 100, audit=True)]
        self.assertEqual(self.audit(events)["false"], 1)

    def test_false_fail_is_counted_even_when_a_later_head_passes(self):
        events = [
            shadow("o/r#10", "a" * 40, 100, audit=True),
            shadow("o/r#10", "b" * 40, 200, audit=False),
        ]
        self.assertEqual(self.audit(events)["false"], 1)

    def test_merge_pass_on_another_pr_does_not_repair_pre_merge(self):
        events = [shadow("o/r#6", "a" * 40, 100, hf=CONFIRMED)]
        wrong_pr = [
            {
                "issue": "o/r#60",
                "pr": "o/r#99",
                "merge_sha": "c" * 40,
                "result": "PASS",
                "created_ts": 300,
                "check_evidence": [REPAIR_PASS],
            }
        ]
        self.assertEqual(self.audit(events, wrong_pr)["real"], 0)

    def test_legacy_issue_pass_without_check_evidence_is_unconfirmed(self):
        events = [shadow("o/r#6", "a" * 40, 100, hf=CONFIRMED)]
        legacy = [{"issue": "o/r#60", "result": "PASS", "created_ts": 300}]
        self.assertEqual(self.audit(events, legacy)["real"], 0)

    def test_only_observed_pr_does_not_establish_the_legacy_pass_identity(self):
        events = [shadow("o/r#6", "a" * 40, 100, hf=CONFIRMED)]
        legacy = [
            {
                "issue": "o/r#60",
                "result": "PASS",
                "created_ts": 300,
                "check_evidence": [REPAIR_PASS],
            }
        ]
        self.assertEqual(self.audit(events, legacy)["real"], 0)

    def test_exact_pr_repair_with_no_return_code_is_unconfirmed(self):
        events = [shadow("o/r#6", "a" * 40, 100, hf=CONFIRMED)]
        passed = [
            {
                "pr": "o/r#6",
                "merge_sha": "b" * 40,
                "result": "PASS",
                "created_ts": 300,
                "check_evidence": [{**REPAIR_PASS, "returncode": None}],
            }
        ]
        self.assertEqual(self.audit(events, passed)["real"], 0)

    def test_ambiguous_issue_pass_with_check_evidence_does_not_attach(self):
        events = [
            shadow("o/r#6", "a" * 40, 100, hf=CONFIRMED),
            shadow("o/r#8", "c" * 40, 50, hf=None),
        ]
        legacy = [
            {
                "issue": "o/r#60",
                "result": "PASS",
                "created_ts": 300,
                "check_evidence": [REPAIR_PASS],
            }
        ]
        self.assertEqual(self.audit(events, legacy)["real"], 0)

    def test_changed_check_on_merge_pass_does_not_count_as_repair(self):
        events = [shadow("o/r#6", "a" * 40, 100, hf=CONFIRMED)]
        changed = [
            {
                "issue": "o/r#60",
                "pr": "o/r#6",
                "merge_sha": "b" * 40,
                "result": "PASS",
                "created_ts": 300,
                "check_evidence": [
                    {
                        **REPAIR_PASS,
                        "id": "AC1-CMD",
                        "status": "PASS",
                        "command": "python -m pytest checks/other.py::test_z",
                        "command_hash": "2" * 64,
                        "failing_nodes": None,
                    }
                ],
            }
        ]
        self.assertEqual(self.audit(events, changed)["real"], 0)


class ProbeTests(unittest.TestCase):
    def read(self, **audit):
        base = {
            "real": 0,
            "real_post_merge": [],
            "real_pre_merge": [],
            "false": 0,
            "superseded": [],
            "post_merge_fail_unconfirmed": [],
            "head_failures": {},
            "executed_prs": 3,
            "prs": 9,
        }
        with patch.object(gate, "defect_audit", return_value={**base, **audit}):
            return renewal_conditions.runtime_ac_real_defect({}, held_since=0, now=1)

    def test_waiting_pass_and_cannot_arrive(self):
        self.assertEqual(self.read()["state"], "waiting")
        self.assertEqual(self.read(real=1, real_post_merge=["o/r#1"])["state"], "pass")
        stuck = self.read(real=1, real_post_merge=["o/r#1"], false=1)
        self.assertEqual(stuck["state"], "cannot_arrive")
        self.assertIn("cannot pass before the stop rule", stuck["line"])
        with patch.object(gate, "defect_audit", return_value={"error": "locked"}):
            got = renewal_conditions.runtime_ac_real_defect({}, held_since=0, now=1)
        self.assertEqual(got["state"], "unmeasured")


class SettledHoldTests(unittest.TestCase):
    """A passing settlement writes the new renewal BEFORE the settlement of the old hold."""

    def test_a_hold_renewed_by_a_settlement_can_take_a_condition(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "capabilities.json"
            row = capabilities._blank_capability("rac")
            row.update(status="wired", expiry=1_000)
            capabilities.save({"rac": row}, ledger)
            renewal_conditions.PROBES["_stub"] = lambda params, **_: renewal_conditions._reading(
                "waiting", "stub"
            )
            try:
                condition = {"probe": "_stub", "measure": "m", "source": "s"}
                capabilities.renew(
                    "rac",
                    reason="hold",
                    evidence_refs=["x"],
                    path=ledger,
                    timestamp=900,
                    condition=condition,
                )
                done = capabilities.settle_condition(
                    "rac", verdict="pass", reading="r", path=ledger, timestamp=1_000, acting=1
                )
                self.assertEqual(done["action"], "renewed")
                cap = capabilities.load(ledger, create=False)["rac"]
                self.assertIsNone(capabilities.pending_condition(cap))  # renewed with no condition
                self.assertTrue(
                    capabilities.attach_condition(
                        "rac", condition, source="reopened", path=ledger, timestamp=1_100
                    )
                )
                cap = capabilities.load(ledger, create=False)["rac"]
                held = capabilities.pending_condition(cap)
                self.assertEqual(held["held_since"], 1_000)  # the renewal the settlement wrote
                self.assertEqual(held["stop_rule"], cap["expiry"])
                # Once: a second attachment finds the condition already there.
                self.assertFalse(
                    capabilities.attach_condition("rac", condition, source="again", path=ledger)
                )
            finally:
                renewal_conditions.PROBES.pop("_stub", None)


if __name__ == "__main__":
    unittest.main()
