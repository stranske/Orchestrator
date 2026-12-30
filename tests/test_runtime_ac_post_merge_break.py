"""Post-merge rechecks consume real local_verify verdicts through the shared runner."""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import venv
import zipfile
from contextlib import contextmanager, redirect_stderr
from importlib import metadata
from pathlib import Path
from unittest.mock import patch

import pytest

import backlog
import capabilities
import durability_sweep
import feedback
import provision
import runtime_ac
import runtime_ac_gate as gate


@pytest.fixture(autouse=True)
def _runtime_ac_restored(monkeypatch):
    """These tests cover the check as it runs when restored; its retirement (2026-12-30) has its own
    file, test_runtime_ac_checks_retired.py."""
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, "runtime-ac-checks", raising=False)


def _counts(summary: dict) -> dict:
    """The two counts these tests pin; the summary also carries the line's attempted/deferred/
    error_classes/budget/off fields, pinned in test_durability_post_merge_errors."""
    return {key: summary[key] for key in ("rechecked", "errors")}


class PostMergeBreakTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name).resolve()
        self.root = root
        self.checkout = root / "checkout"
        self.checkout.mkdir()
        env = os.environ.copy()
        for key in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_COMMON_DIR",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        ):
            env.pop(key, None)
        env.update(
            ORCH_STATE_DIR=str(root / "state"),
            ORCH_LOCAL_RUNTIME=str(root / "runtime"),
            ORCH_FEEDBACK_DB=str(root / "brain.db"),
            ORCH_CAPABILITIES_PATH=str(root / "ledger.jsonl"),
            ORCH_RUNTIME_AC_ALLOW_COMMANDS="1",
            ORCH_WORKTREE_GIT_REFUSAL_LOG=str(root / "refusals.jsonl"),
        )
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.enterContext(patch.object(feedback, "DB_PATH", root / "brain.db"))
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.checkout / "behavior.py").write_text("DELIVERED = False\n")
        self.git("add", "behavior.py")
        self.git("commit", "-qm", "before delivery")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.checkout), *args], text=True, stderr=subprocess.PIPE
        ).strip()

    def merged_spec(self, *, delivered, hollow=False):
        # These verdict/delivery fixtures reuse pytest's installed environment;
        # environment provisioning has its own isolated tests below.
        (self.checkout / ".venv").symlink_to(sys.prefix, target_is_directory=True)
        (self.checkout / "behavior.py").write_text(f"DELIVERED = {delivered!r}\n")
        tests = self.checkout / "tests"
        tests.mkdir()
        assertion = "True" if hollow else "DELIVERED"
        (tests / "test_delivered.py").write_text(
            "import unittest\nfrom behavior import DELIVERED\n\n"
            "class Delivery(unittest.TestCase):\n"
            f"    def test_delivered(self):\n        self.assertTrue({assertion})\n"
        )
        self.git("add", "behavior.py", "tests")
        self.git("commit", "-qm", "merged delivery")
        head = self.git("rev-parse", "HEAD")
        spec = runtime_ac.author_issue_spec(
            "owner/repo#1",
            "## Acceptance Criteria\n- Named test: `tests/test_delivered.py`.\n",
        )
        # An operator-authored break check can carry its own named test command.
        criterion = spec["acceptance_criteria"][0]
        criterion["evidence_required"] = ["test_output", "deliberate_break"]
        criterion["checks"] = [
            {
                "id": "AC1-BREAK",
                "name": "Delivered behavior distinguishes the merge from its parent",
                "type": "deliberate_break",
                "test_cmd": f"{shlex.quote(sys.executable)} -m unittest discover -s tests",
                "test_paths": ["tests/test_delivered.py"],
                "base_ref": "unavailable-authored-base",
                "worktree": "/unavailable-authored-checkout",
            }
        ]
        self.assertEqual(runtime_ac.validate_spec(spec), [])
        return spec, head

    def recheck(self, *, delivered, hollow=False):
        spec, head = self.merged_spec(delivered=delivered, hollow=hollow)
        original = json.dumps(spec, sort_keys=True)
        # The display tail is intentionally bounded; inspect the actual executed
        # structured proof before truncation while preserving production grading.
        completed_proofs = []
        completed_result = runtime_ac._completed_result

        def retain_completed(check, completed, duration):
            if check.get("type") == "deliberate_break":
                completed_proofs.append(completed.stdout)
            return completed_result(check, completed, duration)

        with patch.object(runtime_ac, "_completed_result", side_effect=retain_completed):
            result = gate.recheck_merged(spec, self.checkout)
        self.assertEqual(json.dumps(spec, sort_keys=True), original)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        run = json.loads(result["transcript"])
        self.assertEqual(len(run["check_results"]), 1)
        self.assertEqual(len(completed_proofs), 1)
        proof = json.loads(completed_proofs[0])
        self.assertEqual(
            run["check_results"][0]["stdout_tail"], runtime_ac._tail(completed_proofs[0])
        )
        self.assertLessEqual(len(run["check_results"][0]["stdout_tail"]), runtime_ac.TAIL_CHARS)
        self.assertEqual(proof["base_ref"], "HEAD^")
        self.assertEqual(Path(proof["worktree"]).resolve(), self.checkout.resolve())
        self.assertEqual(shlex.split(proof["green"]["cmd"])[0], result["interpreter"])
        return result, proof

    def sweep_case(
        self,
        *,
        delivered=False,
        hollow=False,
        reopen=True,
        fail_label=False,
        fail_comment_after_post=False,
        fail_reopen=False,
        issue_already_open=False,
        merge_ci_green=False,
        tip_shas=None,
    ):
        spec, head = self.merged_spec(delivered=delivered, hollow=hollow)
        if tip_shas is not None:
            criterion = spec["acceptance_criteria"][0]
            criterion["evidence_required"] = ["test_output"]
            criterion["checks"] = [
                {
                    "id": "AC1-CMD",
                    "name": "Verify delivery from the checkout",
                    "type": "command",
                    "command": "python3 -m pytest tests/test_delivered.py",
                    "expected": "exit_0",
                }
            ]
        target = "owner/repo#2"
        spec["verification"]["target"] = target
        root = self.root / "specs"
        root.mkdir()
        gate.spec_path(target, spec_dir=root).write_text(json.dumps(spec))
        self.enterContext(
            patch.dict(
                os.environ,
                ORCH_RUN_RUNTIME_AC="1",
                ORCH_RUNTIME_AC_REOPEN="1" if reopen else "0",
            )
        )
        self.enterContext(patch.object(backlog, "SUPPORTED_REPOS", ["owner/repo"]))
        self.enterContext(
            patch.object(
                durability_sweep,
                "_merged_verifier_candidates",
                return_value={("owner/repo", 2): {"fixture"}},
            )
        )
        provisions, calls, comments = [], [], []

        @contextmanager
        def provider(actual_target, actual_head):
            self.assertEqual(actual_target, target)
            self.assertIn(actual_head, [head, *(tip_shas or [])])
            provisions.append(actual_head)
            yield self.checkout

        self.enterContext(patch.object(provision, "temporary_exact_head_worktree", provider))

        def gh(args):
            calls.append(args)
            if tip_shas and args == ["gh", "api", "repos/owner/repo/commits/HEAD"]:
                return {"sha": tip_shas[-1]}, None
            if args[1:3] == ["api", "graphql"]:
                return {
                    "data": {
                        "repository": {
                            "object": {
                                "oid": head,
                                "statusCheckRollup": {
                                    "state": "SUCCESS" if merge_ci_green else "FAILURE"
                                },
                            }
                        }
                    }
                }, None
            if args[1:3] == ["pr", "view"]:
                return {
                    "state": "MERGED",
                    "mergeCommit": {"oid": head},
                    "closingIssuesReferences": [{"number": 1}],
                }, None
            if "--slurp" in args:
                return [comments], None
            if args == ["gh", "api", "repos/owner/repo/issues/1"]:
                return ({"state": "open"} if issue_already_open else {"state": "closed"}), None
            if "POST" in args and args[4].endswith("/comments"):
                comments.append({"body": args[-1].removeprefix("body=")})
                if fail_comment_after_post and len(comments) == 1:
                    return None, "comment response lost after posting"
            if "PATCH" in args and fail_reopen:
                if sum("PATCH" in call for call in calls) == 1:
                    return None, "temporary reopen API failure"
            if "labels[]=runtime-ac:reopened" in args and fail_label:
                if sum("labels[]=runtime-ac:reopened" in call for call in calls) == 1:
                    return None, "temporary label API failure"
            return {}, None

        def run():
            return durability_sweep._post_merge_rechecks(
                dry_run=False, gh=gh, now=1792022400, spec_dir=root
            )

        return run, calls, comments, provisions, head

    def post_merge_payloads(self):
        with feedback._conn() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM completion_events "
                "WHERE producer='runtime_ac_gate' AND phase='post_merge_recheck'"
            ).fetchall()
        return [
            payload["runtime_ac_post_merge"]
            for row in rows
            if isinstance((payload := json.loads(row[0])).get("runtime_ac_post_merge"), dict)
        ]

    def test_invalid_persisted_rows_recover_without_repeating_valid_delivery(self):
        payloads = [
            "{",
            "{}",
            '{"rejection_codes":["invalid"]}',
            '{"runtime_ac_post_merge":true}',
            '{"runtime_ac_post_merge":{}}',
            '{"runtime_ac_post_merge":{"result":"PASS","delivery_complete":true}}',
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                case = type(self)()
                case.setUp()
                try:
                    with patch.object(
                        gate,
                        "recheck_merged",
                        return_value={
                            "result": "UNRUNNABLE",
                            "transcript": "isolated recovery control",
                        },
                    ):
                        run, calls, comments, provisions, head = case.sweep_case()
                        self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
                        with feedback._conn() as conn:
                            conn.execute(
                                "UPDATE completion_events SET payload_json=? "
                                "WHERE producer='runtime_ac_gate' AND phase='post_merge_recheck'",
                                (payload,),
                            )
                        self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
                        self.assertEqual(provisions, [head, head])
                        self.assertTrue(case.post_merge_payloads()[0]["delivery_complete"])
                        self.assertEqual(_counts(run()), {"rechecked": 0, "errors": []})
                        self.assertEqual(provisions, [head, head])
                        self.assertEqual(len(comments), 1)
                finally:
                    case.doCleanups()

    def test_real_broken_merge_comments_reopens_and_delivers_once(self):
        run, calls, comments, provisions, head = self.sweep_case()
        self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
        payloads = self.post_merge_payloads()
        self.assertEqual(len(payloads), 1)
        payload = payloads[0]
        self.assertEqual(payload["result"], "FAIL")
        self.assertTrue(payload["reopened"] and payload["delivery_complete"])
        self.assertEqual(payload["interpreter"], str(self.checkout / ".venv/bin/python"))
        self.assertEqual(len(comments), 1)
        self.assertTrue(comments[0]["body"].startswith(f"runtime-AC post-merge FAIL on {head}"))
        transcript = Path(payload["transcript_path"]).read_text()
        self.assertIn("FAIL_BROKEN", transcript)
        self.assertIn(transcript, comments[0]["body"])
        self.assertEqual(_counts(run()), {"rechecked": 0, "errors": []})
        self.assertEqual(self.post_merge_payloads(), payloads)
        self.assertEqual(provisions, [head])
        self.assertEqual(len(comments), 1)
        self.assertEqual(sum("PATCH" in call for call in calls), 1)
        self.assertEqual(sum("labels[]=runtime-ac:reopened" in call for call in calls), 1)

    def test_real_broken_merge_with_reopen_off_only_comments(self):
        run, calls, comments, provisions, head = self.sweep_case(reopen=False)
        self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
        self.assertEqual(_counts(run()), {"rechecked": 0, "errors": []})
        self.assertEqual(len(comments), 1)
        self.assertTrue(comments[0]["body"].startswith(f"runtime-AC post-merge FAIL on {head}"))
        self.assertEqual(provisions, [head])
        self.assertFalse(any("PATCH" in call for call in calls))
        self.assertFalse(any("labels[]=runtime-ac:reopened" in call for call in calls))
        payloads = self.post_merge_payloads()
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["result"], "FAIL")
        self.assertFalse(payloads[0]["reopened"])

    def test_fail_superseded_on_main_tip_comments_and_never_reopens(self):
        """PAEM#2570: true at its merge commit, already repaired on main. No reopen, no agent run."""
        tip = "f" * 40
        with patch.object(
            durability_sweep,
            "_main_tip",
            return_value={"verdict": "superseded", "sha": tip, "reason": None},
        ) as checked:
            run, calls, comments, provisions, head = self.sweep_case()
            self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
        payload = self.post_merge_payloads()[0]
        self.assertEqual(payload["result"], "FAIL")
        self.assertEqual(payload["main_tip"]["verdict"], "superseded")
        self.assertEqual(payload["pr"], "owner/repo#2")
        self.assertFalse(payload["reopened"])
        self.assertTrue(payload["delivery_complete"])
        self.assertEqual(
            checked.call_args.args[4],
            [{"id": "AC1-BREAK", "type": "deliberate_break", "failing_nodes": None}],
        )
        self.assertIn(
            "superseded: the failing checks pass on main's tip " + tip[:12], comments[0]["body"]
        )
        self.assertFalse(any("PATCH" in call for call in calls))
        self.assertFalse(any("labels[]=runtime-ac:reopened" in call for call in calls))

    def test_fail_that_reproduces_on_main_tip_still_reopens(self):
        with patch.object(
            durability_sweep, "_main_tip", return_value={"verdict": "reproduces", "sha": "e" * 40}
        ):
            run, calls, comments, provisions, head = self.sweep_case()
            self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
        payload = self.post_merge_payloads()[0]
        self.assertTrue(payload["reopened"])
        self.assertEqual(sum("PATCH" in call for call in calls), 1)

    def test_pending_legacy_fail_reruns_its_transcript_check_before_reopen(self):
        tip_shas = []
        run, calls, comments, provisions, head = self.sweep_case(
            fail_comment_after_post=True, tip_shas=tip_shas
        )
        first = run()
        self.assertTrue(first["errors"], first)
        self.assertIn("comment response lost", first["errors"][0])
        self.assertEqual(self.post_merge_payloads()[0]["check_evidence"][0]["returncode"], 1)
        with feedback._conn() as conn:
            conn.execute(
                "UPDATE completion_events SET payload_json = json_remove(payload_json, "
                "'$.runtime_ac_post_merge.main_tip', '$.runtime_ac_post_merge.failed_checks') "
                "WHERE phase = 'post_merge_recheck'"
            )
        (self.checkout / "behavior.py").write_text("DELIVERED = True\n")
        self.git("commit", "-qam", "repair on main tip")
        tip_shas.append(self.git("rev-parse", "HEAD"))
        self.assertEqual(_counts(run()), {"rechecked": 0, "errors": []})
        stored = self.post_merge_payloads()[0]
        self.assertEqual(
            stored["failed_checks"],
            [
                {
                    "id": "AC1-CMD",
                    "type": "command",
                    "failing_nodes": ["tests/test_delivered.py::Delivery::test_delivered"],
                }
            ],
        )
        self.assertEqual(
            stored["main_tip"], {"verdict": "superseded", "sha": tip_shas[-1], "reason": None}
        )
        self.assertTrue(stored["delivery_complete"])
        self.assertFalse(any("PATCH" in call for call in calls))
        self.assertEqual(provisions, [head, tip_shas[-1]])
        self.assertEqual(len(comments), 1)

    def test_shadow_head_records_the_return_code_of_a_non_pytest_check(self):
        _, head = self.merged_spec(delivered=True)
        target = "owner/repo#2"
        spec = gate._command_spec(str(self.checkout), "python3 -m unittest discover -s tests")
        spec["verification"].update(target=target, shadow_only=True)
        spec["acceptance_criteria"][0]["evidence_required"] = ["test_output"]
        check = spec["acceptance_criteria"][0]["checks"][0]
        check.update(expected="exit_0")
        check.pop("contains")
        gate.spec_path(target, spec_dir=self.root).write_text(json.dumps(spec))
        result = gate.observe_shadow_spec(
            target,
            "non-pytest-head",
            spec_dir=self.root,
            env={"ORCH_RUN_RUNTIME_AC": "1", "ORCH_RUNTIME_AC_ALLOW_COMMANDS": "1"},
            worktree=self.checkout,
            head_sha=head,
        )
        self.assertEqual(result["status"], "executed")
        evidence = gate.feedback.runtime_ac_gate_events()[0]["audit_evidence"]
        self.assertEqual(
            [(row["id"], row["type"], row["status"], row["returncode"]) for row in evidence],
            [("AC1-CMD", "command", "PASS", 0)],
        )

    def test_real_hollow_break_comments_once_and_never_reopens(self):
        run, calls, comments, provisions, head = self.sweep_case(delivered=True, hollow=True)
        self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
        self.assertEqual(_counts(run()), {"rechecked": 0, "errors": []})
        self.assertEqual(len(comments), 1)
        self.assertTrue(
            comments[0]["body"].startswith(f"runtime-AC post-merge UNRUNNABLE on {head}")
        )
        self.assertIn("FAIL_HOLLOW", comments[0]["body"])
        self.assertEqual(provisions, [head])
        self.assertFalse(any("PATCH" in call for call in calls))
        self.assertFalse(any("labels[]=runtime-ac:reopened" in call for call in calls))
        payloads = self.post_merge_payloads()
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["result"], "UNRUNNABLE")
        self.assertFalse(payloads[0]["reopened"])

    def test_completed_receipt_rejects_tampered_transcript(self):
        run, calls, comments, provisions, head = self.sweep_case(delivered=True)
        self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
        payload = self.post_merge_payloads()[-1]
        Path(payload["transcript_path"]).write_text("CORRUPTED transcript")
        writes = [call for call in calls if "POST" in call or "PATCH" in call]
        second = run()
        self.assertEqual(second["rechecked"], 0)
        self.assertIn("post-merge transcript hash mismatch", second["errors"][0])
        self.assertEqual(provisions, [head])
        self.assertEqual([call for call in calls if "POST" in call or "PATCH" in call], writes)

    def test_completed_receipt_rejects_redirected_transcript(self):
        run, calls, comments, provisions, head = self.sweep_case(delivered=True)
        self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
        with feedback._conn() as conn:
            event_id, raw = conn.execute(
                "SELECT event_id,payload_json FROM completion_events "
                "WHERE producer='runtime_ac_gate' AND phase='post_merge_recheck'"
            ).fetchone()
            payload = json.loads(raw)
            receipt = payload["runtime_ac_post_merge"]
            redirect = self.root / "redirect.txt"
            redirect.write_bytes(Path(receipt["transcript_path"]).read_bytes())
            receipt["transcript_path"] = str(redirect)
            conn.execute(
                "UPDATE completion_events SET payload_json=? WHERE event_id=?",
                (json.dumps(payload), event_id),
            )
        self.assertIn("not the canonical artifact", run()["errors"][0])
        self.assertEqual(provisions, [head])

    def test_partial_receipt_rejects_missing_transcript_before_delivery(self):
        run, calls, comments, provisions, head = self.sweep_case(fail_reopen=True)
        self.assertEqual(run()["rechecked"], 1)
        Path(self.post_merge_payloads()[0]["transcript_path"]).unlink()
        writes = [call for call in calls if "POST" in call or "PATCH" in call]
        self.assertTrue(run()["errors"])
        self.assertFalse(self.post_merge_payloads()[0]["delivery_complete"])
        self.assertEqual(provisions, [head])
        self.assertEqual([call for call in calls if "POST" in call or "PATCH" in call], writes)

    def test_real_break_label_retry_preserves_execution_comment_and_reopen(self):
        run, calls, comments, provisions, head = self.sweep_case(fail_label=True)
        first = run()
        self.assertEqual(first["rechecked"], 1)
        self.assertIn("temporary label API failure", first["errors"][0])
        payloads = self.post_merge_payloads()
        self.assertEqual(len(payloads), 1)
        self.assertTrue(payloads[0]["commented"] and payloads[0]["reopened"])
        self.assertFalse(payloads[0]["delivery_complete"])
        self.assertEqual(_counts(run()), {"rechecked": 0, "errors": []})
        self.assertTrue(self.post_merge_payloads()[0]["delivery_complete"])
        self.assertEqual(_counts(run()), {"rechecked": 0, "errors": []})
        self.assertEqual(provisions, [head])
        self.assertEqual(len(comments), 1)
        self.assertEqual(sum("PATCH" in call for call in calls), 1)
        self.assertEqual(sum("labels[]=runtime-ac:reopened" in call for call in calls), 2)

    def test_real_break_lost_comment_response_reuses_remote_marker(self):
        run, calls, comments, provisions, head = self.sweep_case(fail_comment_after_post=True)
        first = run()
        self.assertEqual(first["rechecked"], 1)
        self.assertIn("comment response lost after posting", first["errors"][0])
        payloads = self.post_merge_payloads()
        self.assertEqual(len(payloads), 1)
        initial = payloads[0]
        self.assertEqual(initial["result"], "FAIL")
        self.assertFalse(
            initial["commented"] or initial["reopened"] or initial["delivery_complete"]
        )
        self.assertEqual(len(comments), 1)
        self.assertTrue(comments[0]["body"].startswith(f"runtime-AC post-merge FAIL on {head}"))
        self.assertIn(Path(initial["transcript_path"]).read_text(), comments[0]["body"])
        self.assertFalse(any("PATCH" in call for call in calls))

        self.assertEqual(_counts(run()), {"rechecked": 0, "errors": []})
        final = self.post_merge_payloads()
        self.assertEqual(len(final), 1)
        self.assertTrue(final[0]["commented"] and final[0]["reopened"])
        self.assertTrue(final[0]["delivery_complete"])
        self.assertEqual(final[0]["transcript_hash"], initial["transcript_hash"])
        self.assertEqual(final[0]["merge_sha"], head)
        self.assertEqual(provisions, [head])
        self.assertEqual(len(comments), 1)
        self.assertEqual(sum("PATCH" in call for call in calls), 1)
        self.assertEqual(sum("labels[]=runtime-ac:reopened" in call for call in calls), 1)
        writes = [call for call in calls if "POST" in call or "PATCH" in call]
        self.assertEqual(_counts(run()), {"rechecked": 0, "errors": []})
        self.assertEqual(self.post_merge_payloads(), final)
        self.assertEqual([call for call in calls if "POST" in call or "PATCH" in call], writes)

    def test_real_break_reopen_retry_preserves_execution_and_comment(self):
        run, calls, comments, provisions, head = self.sweep_case(fail_reopen=True)
        first = run()
        self.assertEqual(first["rechecked"], 1)
        self.assertIn("temporary reopen API failure", first["errors"][0])
        payloads = self.post_merge_payloads()
        self.assertEqual(len(payloads), 1)
        initial = payloads[0]
        self.assertEqual(initial["result"], "FAIL")
        self.assertTrue(initial["commented"])
        self.assertFalse(initial["reopened"] or initial["delivery_complete"])
        self.assertFalse(any("labels[]=runtime-ac:reopened" in call for call in calls))

        self.assertEqual(_counts(run()), {"rechecked": 0, "errors": []})
        final = self.post_merge_payloads()
        self.assertEqual(len(final), 1)
        self.assertTrue(final[0]["commented"] and final[0]["reopened"])
        self.assertTrue(final[0]["delivery_complete"])
        self.assertEqual(final[0]["transcript_hash"], initial["transcript_hash"])
        self.assertEqual(final[0]["merge_sha"], head)
        self.assertEqual(provisions, [head])
        self.assertEqual(len(comments), 1)
        self.assertEqual(sum("PATCH" in call for call in calls), 2)
        self.assertEqual(sum("labels[]=runtime-ac:reopened" in call for call in calls), 1)
        writes = [call for call in calls if "POST" in call or "PATCH" in call]
        self.assertEqual(_counts(run()), {"rechecked": 0, "errors": []})
        self.assertEqual(self.post_merge_payloads(), final)
        self.assertEqual([call for call in calls if "POST" in call or "PATCH" in call], writes)

    def deepen_checkout(self):
        # The real storage-owned TMPDIR can be deep. Keep the real Git fixture
        # and executed commands; do not make the production display tail larger.
        deep = self.root / ("nested-source-" + "a" * 80) / ("nested-proof-" + "b" * 80) / "checkout"
        deep.parent.mkdir(parents=True)
        self.checkout.rename(deep)
        self.checkout = deep

    def test_broken_merge_is_fail_from_real_deliberate_break(self):
        self.deepen_checkout()
        result, proof = self.recheck(delivered=False)
        self.assertEqual(proof["verdict"], "FAIL_BROKEN")
        self.assertIn("AssertionError", proof["green"]["stderr_tail"])
        self.assertEqual(result["result"], "FAIL")

    def test_delivered_merge_passes_real_parent_comparison(self):
        self.deepen_checkout()
        result, proof = self.recheck(delivered=True)
        self.assertEqual(proof["verdict"], "PASS")
        self.assertEqual(proof["green"]["returncode"], 0)
        self.assertEqual(proof["red"]["returncode"], 1)
        self.assertEqual(result["result"], "PASS")

    def test_hollow_break_stays_unrunnable(self):
        self.deepen_checkout()
        result, proof = self.recheck(delivered=True, hollow=True)
        self.assertEqual(proof["verdict"], "FAIL_HOLLOW")
        self.assertEqual(proof["green"]["returncode"], 0)
        self.assertEqual(proof["red"]["returncode"], 0)
        self.assertEqual(result["result"], "UNRUNNABLE")
        self.assertEqual(result["reason"], "hollow_break")
        row = json.loads(result["transcript"])["check_results"][0]
        self.assertEqual(row["deliberate_break_result"]["verdict"], "FAIL_HOLLOW")
        self.assertLessEqual(len(row["stdout_tail"]), runtime_ac.TAIL_CHARS)

    def test_break_tool_failures_never_count_as_assertion_failures(self):
        spec = runtime_ac.author_issue_spec(
            "owner/repo#1", "## Acceptance Criteria\n- Inspect the delivered behavior.\n"
        )
        for verdict, error, code, output in (
            ("ERROR", "base extraction failed", 0, "1 passed"),
            ("FAIL_BROKEN", None, 2, "ERROR collecting tests: ImportError"),
            ("FAIL_BROKEN", None, 4, "ERROR: not found: tests/missing.py"),
            ("FAIL_BROKEN", None, 5, "no tests ran"),
            ("FAIL_BROKEN", None, 1, "No module named pytest"),
            ("FAIL_BROKEN", None, 1, "FAILED (errors=1)"),
        ):
            with self.subTest(verdict=verdict, code=code, output=output):
                run = {
                    "gate": {"verdict": "FAIL"},
                    "check_results": [
                        {
                            "type": "deliberate_break",
                            "status": "FAIL",
                            "stdout_tail": json.dumps(
                                {
                                    "verdict": verdict,
                                    "error": error,
                                    "green": {"returncode": code, "stdout_tail": output},
                                }
                            ),
                        }
                    ],
                }
                with (
                    patch.object(runtime_ac, "run_verification", return_value=run),
                    patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
                ):
                    result = gate.recheck_merged(spec, self.checkout)
                self.assertEqual(result["result"], "UNRUNNABLE")

        # A malformed full native output can end in valid-looking display JSON.
        # The new source carrier must be PRESENT+invalid and cannot fall back.
        legacy_proof = {
            "verdict": "FAIL_BROKEN",
            "error": None,
            "green": {
                "returncode": 1,
                "stdout_tail": "1 failed\nAssertionError: wrong behavior",
                "stderr_tail": "",
            },
        }
        deceptive = "not JSON" + " " * runtime_ac.TAIL_CHARS + json.dumps(legacy_proof)
        row = runtime_ac._completed_result(
            {"id": "native-proof", "type": "deliberate_break"},
            subprocess.CompletedProcess([], 1, deceptive, ""),
            0,
        )
        self.assertIn("deliberate_break_result", row)
        self.assertIsNone(row["deliberate_break_result"])
        self.assertEqual(json.loads(row["stdout_tail"]), legacy_proof)
        malformed = [
            None,
            {},
            {"verdict": []},
            {"verdict": "unknown"},
            {**legacy_proof, "green": {**legacy_proof["green"], "returncode": True}},
            {**legacy_proof, "extra": "unbound"},
        ]
        for receipt in malformed:
            with self.subTest(receipt=receipt):
                bad = {**row, "deliberate_break_result": receipt}
                with (
                    patch.object(
                        runtime_ac,
                        "run_verification",
                        return_value={"gate": {"verdict": "FAIL"}, "check_results": [bad]},
                    ),
                    patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
                ):
                    held = gate.recheck_merged(spec, self.checkout)
                self.assertEqual(held["result"], "UNRUNNABLE")
                # A new native row with invalid proof cannot clear merely from
                # a PASS status; the legacy absence-only path stays separate.
                with (
                    patch.object(
                        runtime_ac,
                        "run_verification",
                        return_value={
                            "gate": {"verdict": "PASS"},
                            "check_results": [{**bad, "status": "PASS"}],
                        },
                    ),
                    patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
                ):
                    held = gate.recheck_merged(spec, self.checkout)
                self.assertEqual(held["result"], "UNRUNNABLE")
        # Actual emitter consistency: a malformed success, explicit tool error
        # or known failing green code cannot mint a positive row/carrier.
        for payload in (
            {"verdict": "PASS", "green": True},
            {"verdict": "PASS", "green": {"returncode": 1}},
            {"verdict": "PASS", "error": "tool error", "green": {"returncode": 0}},
        ):
            emitted = runtime_ac._completed_result(
                {"id": "contradictory-proof", "type": "deliberate_break"},
                subprocess.CompletedProcess([], 0, json.dumps(payload), ""),
                0,
            )
            self.assertEqual(emitted["status"], "FAIL")
            self.assertEqual(emitted["returncode"], 0)
            with (
                patch.object(
                    runtime_ac,
                    "run_verification",
                    return_value={"gate": {"verdict": "FAIL"}, "check_results": [emitted]},
                ),
                patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
            ):
                held = gate.recheck_merged(spec, self.checkout)
            self.assertEqual(held["result"], "UNRUNNABLE")
        for payload in (
            {"verdict": "PASS"},
            {
                "verdict": "PASS",
                "error": None,
                "green": {"returncode": 0},
                "node_verdict": "INCONCLUSIVE",
                "reason": "per-node warning",
            },
        ):
            emitted = runtime_ac._completed_result(
                {"id": "valid-proof", "type": "deliberate_break"},
                subprocess.CompletedProcess([], 0, json.dumps(payload), ""),
                0,
            )
            self.assertEqual(emitted["status"], "PASS")
            with (
                patch.object(
                    runtime_ac,
                    "run_verification",
                    return_value={"gate": {"verdict": "PASS"}, "check_results": [emitted]},
                ),
                patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
            ):
                accepted = gate.recheck_merged(spec, self.checkout)
            self.assertEqual(accepted["result"], "PASS")
        for code in (1, -9):
            emitted = runtime_ac._completed_result(
                {"id": "nonzero-proof", "type": "deliberate_break"},
                subprocess.CompletedProcess(
                    [],
                    code,
                    json.dumps({"verdict": "PASS", "error": None, "green": {"returncode": 0}}),
                    "",
                ),
                0,
            )
            self.assertEqual(emitted["status"], "FAIL")
            self.assertEqual(emitted["returncode"], code)
        for text in ("", "not JSON", " " * runtime_ac.TAIL_CHARS, "x" * 5000):
            legacy = {"type": "deliberate_break", "status": "PASS", "stdout_tail": text}
            with (
                patch.object(
                    runtime_ac,
                    "run_verification",
                    return_value={"gate": {"verdict": "PASS"}, "check_results": [legacy]},
                ),
                patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
            ):
                held = gate.recheck_merged(spec, self.checkout)
            self.assertEqual(held["result"], "UNRUNNABLE")
        legacy = {
            "type": "deliberate_break",
            "status": "PASS",
            "stdout_tail": json.dumps(
                {"verdict": "PASS", "error": None, "green": {"returncode": 0}}
            ),
        }
        with (
            patch.object(
                runtime_ac,
                "run_verification",
                return_value={"gate": {"verdict": "PASS"}, "check_results": [legacy]},
            ),
            patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
        ):
            accepted = gate.recheck_merged(spec, self.checkout)
        self.assertEqual(accepted["result"], "PASS")
        # Each retained stream/error uses the existing bound; path-heavy extras
        # and red output are not copied into the native summary carrier.
        bounded = runtime_ac.bounded_deliberate_break_result(
            {
                **legacy_proof,
                "error": "e" * 9000,
                "green": {"returncode": 1, "stdout_tail": "a" * 9000, "stderr_tail": "b" * 9000},
                "copied_test_paths": ["p" * 9000],
            }
        )
        self.assertEqual(set(bounded), {"verdict", "error", "green"})
        self.assertEqual(set(bounded["green"]), {"returncode", "stdout_tail", "stderr_tail"})
        self.assertEqual(len(bounded["error"]), runtime_ac.TAIL_CHARS)
        self.assertEqual(len(bounded["green"]["stdout_tail"]), runtime_ac.TAIL_CHARS)
        self.assertEqual(len(bounded["green"]["stderr_tail"]), runtime_ac.TAIL_CHARS)

    def test_a_skipped_acceptance_test_is_not_a_pass(self):
        """2026-11-09: stranske/Workflows#4432 closed as delivered because its canary test skipped when
        the pinned CLI was absent; exit 0 with "1 skipped" read as PASS."""
        spec = runtime_ac.author_issue_spec(
            "owner/repo#1", "## Acceptance Criteria\n- Inspect the delivered behavior.\n"
        )

        def recheck(tail):
            run = {
                "gate": {"verdict": "PASS"},
                "check_results": [
                    {"type": "command", "status": "PASS", "returncode": 0, "stdout_tail": tail}
                ],
            }
            with (
                patch.object(runtime_ac, "run_verification", return_value=run),
                patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
            ):
                return gate.recheck_merged(spec, self.checkout, merge_ci_green=True)

        for tail in (
            "tests/test_canary.py s\n1 skipped in 0.02s",
            "3 passed, 1 skipped in 0.40s",
            "SKIPPED [1] tests/test_canary.py:12: pinned CLI not installed\n2 passed in 0.1s",
            "1 xfailed in 0.05s",
            "Ran 3 tests in 0.001s\n\nOK (skipped=1)",
        ):
            with self.subTest(tail=tail):
                result = recheck(tail)
                self.assertEqual(result["result"], "UNRUNNABLE")
                self.assertEqual(result["reason"], "tests_skipped")
                self.assertNotIn("tests_skipped", gate.RUNNER_SIDE_UNRUNNABLE)  # said on the issue

        # a deliberate break's green half runs the same named test on the merge (CodeRabbit, #1304)
        def break_row(green_tail):
            return {
                "type": "deliberate_break",
                "status": "PASS",
                "deliberate_break_result": runtime_ac.bounded_deliberate_break_result(
                    {
                        "verdict": "PASS",
                        "error": None,
                        "green": {"returncode": 0, "stdout_tail": green_tail, "stderr_tail": ""},
                    }
                ),
            }

        for green_tail, expected in (
            ("1 skipped in 0.01s", "UNRUNNABLE"),
            ("1 passed in 0.01s", "PASS"),
        ):
            with self.subTest(green_tail=green_tail):
                run = {"gate": {"verdict": "PASS"}, "check_results": [break_row(green_tail)]}
                with (
                    patch.object(runtime_ac, "run_verification", return_value=run),
                    patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
                ):
                    result = gate.recheck_merged(spec, self.checkout, merge_ci_green=True)
                self.assertEqual(result["result"], expected)
        for tail in (
            "3 passed in 0.40s",
            "3 passed, 2 deselected in 0.1s",
            "0 skipped",
            "Ran 3 tests\n\nOK",
        ):
            with self.subTest(tail=tail):
                self.assertEqual(recheck(tail)["result"], "PASS")

    def test_spawned_interpreter_failure_is_not_a_delivery_fail(self):
        spec = runtime_ac.author_issue_spec(
            "owner/repo#1", "## Acceptance Criteria\n- Inspect the delivered behavior.\n"
        )
        run = {
            "gate": {"verdict": "FAIL"},
            "check_results": [
                {
                    "type": "command",
                    "status": "FAIL",
                    "returncode": 1,
                    "stderr_tail": (
                        "2 failed\nsubprocess.CalledProcessError: Command "
                        "['/opt/anaconda3/bin/python3', '-c', 'import package']' returned non-zero"
                    ),
                }
            ],
        }
        with (
            patch.object(runtime_ac, "run_verification", return_value=run),
            patch.object(gate, "_worktree_interpreter", return_value="/opt/anaconda3/bin/python3"),
        ):
            result = gate.recheck_merged(spec, self.checkout, merge_ci_green=True)
        self.assertEqual(result["result"], "UNRUNNABLE")
        self.assertEqual(result["reason"], "environment_mismatch")
        self.assertEqual(result["interpreter"], "/opt/anaconda3/bin/python3")

    def test_worktree_interpreter_bootstraps_repository_and_test_dependencies(self):
        (self.checkout / "pyproject.toml").write_text(
            '[project]\nname = "delivery"\nversion = "1"\n'
            '[project.optional-dependencies]\ntest = ["pytest"]\ndev = []\n'
        )
        (self.checkout / "requirements.txt").touch()
        interpreter = str(self.checkout / ".venv/bin/python")
        with (
            patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run,
            patch.dict(
                os.environ,
                PYTHONPATH="/scheduler/src",
                PYTHONHOME="/scheduler/python",
                PIP_TARGET="/scheduler/pip-target",
                PIP_PREFIX="/scheduler/pip-prefix",
                PIP_USER="1",
                PIP_NO_INDEX="1",
                PIP_FIND_LINKS="/scheduler/wheels",
            ),
        ):
            self.assertEqual(gate._worktree_interpreter(self.checkout), interpreter)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[0], [sys.executable, "-m", "venv", str(self.checkout / ".venv")])
        self.assertEqual(
            commands[1],
            [
                interpreter,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "pytest",
                "-r",
                str(self.checkout / "requirements.txt"),
                ".[dev,test]",
            ],
        )
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["cwd"], str(self.checkout))
            self.assertNotIn("PYTHONPATH", call.kwargs["env"])
            self.assertNotIn("PYTHONHOME", call.kwargs["env"])
            for key in ("PIP_TARGET", "PIP_PREFIX", "PIP_USER"):
                self.assertNotIn(key, call.kwargs["env"])
            self.assertEqual(call.kwargs["env"]["PIP_NO_INDEX"], "1")
            self.assertEqual(call.kwargs["env"]["PIP_FIND_LINKS"], "/scheduler/wheels")
        install_env = run.call_args_list[1].kwargs["env"]
        self.assertEqual(install_env["PATH"].split(os.pathsep)[0], str(Path(interpreter).parent))

    def test_worktree_interpreter_installs_the_ci_lock_and_app_extra(self):
        """Inv-Man-Intake#1083 (2026-11-17): requirements.lock carried an optional extra CI installs."""
        (self.checkout / "pyproject.toml").write_text(
            '[project]\nname = "delivery"\nversion = "1"\n'
            "[project.optional-dependencies]\napp = []\ndev = []\nextraction-doc-lineage = []\n"
        )
        (self.checkout / "requirements.lock").touch()
        interpreter = str(self.checkout / ".venv/bin/python")
        with (
            patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run,
            patch.object(gate, "_uv", return_value=None),  # the pip fallback; uv is covered below
        ):
            self.assertEqual(gate._worktree_interpreter(self.checkout), interpreter)
        install = run.call_args_list[1]
        self.assertEqual(
            install.args[0],
            [
                interpreter,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "pytest",
                "-r",
                str(self.checkout / "requirements.lock"),
                ".[app,dev]",
            ],
        )
        self.assertEqual(install.kwargs["timeout"], gate.SETUP_TIMEOUT_LOCK_S)

    def test_a_lock_is_installed_with_uv_when_available(self):
        """pip could not resolve Inv-Man-Intake's universal uv lock; uv (what CI uses) installs it."""
        (self.checkout / "pyproject.toml").write_text(
            '[project]\nname = "delivery"\nversion = "1"\n[project.optional-dependencies]\ndev = []\n'
        )
        (self.checkout / "requirements.lock").touch()
        interpreter = str(self.checkout / ".venv/bin/python")
        with (
            patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run,
            patch.object(gate, "_uv", return_value="/opt/homebrew/bin/uv"),
        ):
            gate._worktree_interpreter(self.checkout)
        self.assertEqual(
            run.call_args_list[1].args[0],
            [
                "/opt/homebrew/bin/uv",
                "pip",
                "install",
                "--python",
                interpreter,
                "pytest",
                "-r",
                str(self.checkout / "requirements.lock"),
                ".[dev]",
            ],
        )

    def test_without_a_lock_uv_is_not_used(self):
        (self.checkout / "pyproject.toml").write_text(
            '[project]\nname = "delivery"\nversion = "1"\n'
        )
        with (
            patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run,
            patch.object(gate, "_uv", return_value="/opt/homebrew/bin/uv"),
        ):
            gate._worktree_interpreter(self.checkout)
        self.assertEqual(run.call_args_list[1].args[0][1:3], ["-m", "pip"])

    def test_failed_environment_setup_never_runs_checks_or_leaves_partial_venv(self):
        spec = runtime_ac.author_issue_spec(
            "owner/repo#1", "## Acceptance Criteria\n- Named test: `tests/test_delivery.py`.\n"
        )

        for stage in ("venv", "pip"):
            for failure in ("exit", "timeout", "os_error"):
                with self.subTest(stage=stage, failure=failure):
                    checkout = self.checkout / f"{stage}-{failure}"
                    checkout.mkdir()
                    environment = checkout / ".venv"
                    interpreter = environment / "bin/python"

                    def setup(command, **kwargs):
                        interpreter.parent.mkdir(parents=True, exist_ok=True)
                        interpreter.touch()
                        if stage in command:
                            if failure == "timeout":
                                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
                            if failure == "os_error":
                                raise OSError("environment setup interrupted")
                            return subprocess.CompletedProcess(command, 1)
                        return subprocess.CompletedProcess(command, 0)

                    with (
                        patch.object(subprocess, "run", side_effect=setup),
                        patch.object(runtime_ac, "run_verification") as verify,
                    ):
                        result = gate.recheck_merged(spec, checkout)
                    self.assertEqual(
                        (result["result"], result["reason"]), ("UNRUNNABLE", "tool_error")
                    )
                    self.assertIsNone(result["interpreter"])
                    verify.assert_not_called()
                    self.assertFalse(environment.exists())

                    # Retry must provision from scratch rather than selecting a
                    # partially installed interpreter or falling back to the scheduler.
                    verification = {
                        "gate": {"verdict": "PASS"},
                        "check_results": [{"type": "command", "status": "PASS"}],
                    }
                    with (
                        patch.object(
                            subprocess, "run", return_value=subprocess.CompletedProcess([], 0)
                        ) as retry,
                        patch.object(
                            runtime_ac, "run_verification", return_value=verification
                        ) as verify,
                    ):
                        result = gate.recheck_merged(spec, checkout)
                    self.assertEqual(result["result"], "PASS", result)
                    self.assertEqual(result["interpreter"], str(interpreter))
                    self.assertEqual(
                        [call.args[0][:3] for call in retry.call_args_list],
                        [[sys.executable, "-m", "venv"], [str(interpreter), "-m", "pip"]],
                    )
                    context = verify.call_args.args[0]["runtime_context"]
                    self.assertEqual(context["python_interpreter"], str(interpreter))
                    self.assertEqual(context["worktree"], str(checkout))

    def test_runner_error_preserves_selected_worktree_interpreter(self):
        spec = runtime_ac.author_issue_spec(
            "owner/repo#1", "## Acceptance Criteria\n- Named test: `tests/test_delivery.py`.\n"
        )
        interpreter = str(self.checkout / ".venv/bin/python")
        with (
            patch.object(gate, "_worktree_interpreter", return_value=interpreter),
            patch.object(runtime_ac, "run_verification", side_effect=RuntimeError("runner failed")),
        ):
            result = gate.recheck_merged(spec, self.checkout)
        self.assertEqual((result["result"], result["reason"]), ("UNRUNNABLE", "tool_error"))
        self.assertEqual(result["interpreter"], interpreter)
        self.assertIn("runner failed", result["transcript"])

    def test_fresh_worktree_installs_repository_and_runs_pytest_offline(self):
        # Repackage the test runner's installed pytest and its dependencies so the
        # real provisioning path can run without network access or a shared venv.
        wheelhouse = self.root / "wheels"
        wheelhouse.mkdir()
        pending = ["pytest"]
        copied = set()
        while pending:
            name = pending.pop()
            try:
                distribution = metadata.distribution(name)
            except metadata.PackageNotFoundError:
                continue
            name = distribution.metadata["Name"]
            if name in copied:
                continue
            copied.add(name)
            for requirement in distribution.requires or []:
                # This fixture requests no extras. Do not copy optional test/doc
                # dependencies just because they happen to be installed on the host.
                # pip still selects applicable platform requirements from the wheels.
                if re.search(r"\bextra\b", requirement.partition(";")[2]):
                    continue
                match = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", requirement)
                if match:
                    pending.append(match.group())
            tag = next(
                line.removeprefix("Tag: ")
                for line in distribution.read_text("WHEEL").splitlines()
                if line.startswith("Tag: ")
            )
            filename = f"{name.replace('-', '_')}-{distribution.version}-{tag}.whl"
            with zipfile.ZipFile(wheelhouse / filename, "w") as archive:
                for entry in distribution.files:
                    if ".." not in entry.parts and entry.suffix != ".pyc":
                        archive.write(distribution.locate_file(entry), str(entry))

        package = self.checkout / "src/runtime_delivery"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("DELIVERED = True\n")
        (self.checkout / "pyproject.toml").write_text(
            '[project]\nname = "runtime-delivery"\nversion = "1.0"\n'
            '[build-system]\nrequires = []\nbuild-backend = "delivery_backend"\n'
            'backend-path = ["."]\n'
        )
        # A stdlib-only backend installs the actual checkout's source, avoiding a
        # dependency on setuptools being present in the host or the new venv.
        build_child = f"import sys; assert sys.prefix == {str(self.checkout / '.venv')!r}"
        (self.checkout / "delivery_backend.py").write_text(
            "from pathlib import Path\nimport subprocess, sys, zipfile\n\n"
            "def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):\n"
            "    for launcher in (sys.executable, 'python', 'python3'):\n"
            f"        subprocess.run([launcher, '-c', {build_child!r}], check=True)\n"
            "    filename = 'runtime_delivery-1.0-py3-none-any.whl'\n"
            "    with zipfile.ZipFile(Path(wheel_directory) / filename, 'w') as archive:\n"
            "        archive.write('src/runtime_delivery/__init__.py', "
            "'runtime_delivery/__init__.py')\n"
            "        archive.writestr('runtime_delivery-1.0.dist-info/METADATA', "
            "'Metadata-Version: 2.1\\nName: runtime-delivery\\nVersion: 1.0\\n')\n"
            "        archive.writestr('runtime_delivery-1.0.dist-info/WHEEL', "
            "'Wheel-Version: 1.0\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n')\n"
            "        archive.writestr('runtime_delivery-1.0.dist-info/RECORD', '')\n"
            "    return filename\n"
        )
        interpreter = str(self.checkout / ".venv/bin/python")
        tests = self.checkout / "tests"
        tests.mkdir()
        child = (
            "import sys, runtime_delivery; from pathlib import Path; "
            f"assert str(Path(sys.executable).parent) == {str(Path(interpreter).parent)!r}; "
            f"assert sys.prefix == {str(self.checkout / '.venv')!r}; "
            f"assert runtime_delivery.__file__.startswith({str(self.checkout / '.venv')!r}); "
            "assert runtime_delivery.DELIVERED"
        )
        (tests / "test_delivery.py").write_text(
            "import subprocess, sys\nimport pytest\n\n"
            "@pytest.mark.parametrize('launcher', [sys.executable, 'python3'])\n"
            "def test_installed_delivery(launcher):\n"
            f"    assert sys.executable == {interpreter!r}\n"
            f"    subprocess.run([launcher, '-c', {child!r}], "
            f"cwd={str(self.root)!r}, check=True)\n"
        )
        scheduler = self.root / "scheduler"
        scheduler_bin = scheduler / "bin"
        scheduler_bin.mkdir(parents=True)
        scheduler_python = scheduler_bin / "python3"
        scheduler_python.write_text("#!/bin/sh\nexit 93\n")
        scheduler_python.chmod(0o755)
        scheduler_source = scheduler / "src"
        scheduler_source.mkdir()
        (scheduler_source / "runtime_delivery.py").write_text("DELIVERED = False\n")
        spec = runtime_ac.author_issue_spec(
            "owner/repo#1", "## Acceptance Criteria\n- Named test: `tests/test_delivery.py`.\n"
        )
        self.assertFalse((self.checkout / ".venv").exists())
        with patch.dict(
            os.environ,
            PIP_NO_INDEX="1",
            PIP_FIND_LINKS=str(wheelhouse),
            PATH=str(scheduler_bin) + os.pathsep + os.environ.get("PATH", ""),
            PYTHONPATH=str(scheduler_source),
            PYTHONHOME=str(scheduler / "unavailable-python"),
            VIRTUAL_ENV=str(scheduler),
            PIP_TARGET=str(scheduler / "pip-target"),
            PIP_PREFIX=str(scheduler / "pip-prefix"),
            PIP_USER="1",
        ):
            result = gate.recheck_merged(spec, self.checkout)
        self.assertEqual(result["result"], "PASS", result)
        self.assertEqual(result["interpreter"], interpreter)
        row = json.loads(result["transcript"])["check_results"][0]
        self.assertEqual(row["interpreter"], interpreter)
        self.assertEqual(shlex.split(row["command"])[0], interpreter)
        self.assertIn("2 passed", row["stdout_tail"])
        self.assertFalse((scheduler / "pip-target").exists())
        self.assertFalse((scheduler / "pip-prefix").exists())

    def test_tool_only_pyproject_does_not_require_a_distribution(self):
        (self.checkout / "pyproject.toml").write_text("[tool.black]\nline-length = 100\n")
        with patch.object(
            subprocess, "run", return_value=subprocess.CompletedProcess([], 0)
        ) as run:
            interpreter = gate._worktree_interpreter(self.checkout)
        self.assertEqual(
            run.call_args.args[0],
            [interpreter, "-m", "pip", "install", "--disable-pip-version-check", "pytest"],
        )

    def test_merge_ci_must_belong_to_the_merge_commit(self):
        sha = "a" * 40
        for oid, state, expected in (
            (sha, "SUCCESS", True),
            (sha, "PENDING", False),
            (sha, "FAILURE", False),
            ("b" * 40, "SUCCESS", False),
        ):
            with self.subTest(oid=oid, state=state):
                response = {
                    "data": {
                        "repository": {
                            "object": {
                                "oid": oid,
                                "statusCheckRollup": {"state": state},
                            }
                        }
                    }
                }
                self.assertEqual(
                    durability_sweep._merged_ci_green(
                        "owner/repo", sha, lambda _: (response, None)
                    ),
                    expected,
                )
        self.assertFalse(durability_sweep._merged_ci_green("owner/repo", sha, lambda _: ({}, None)))

    def test_python_and_pytest_launchers_use_worktree_environment_without_coverage(self):
        interpreter = str(self.checkout / ".venv/bin/python")
        for launcher in ("python3", "/scheduler/bin/python3.12", "pytest", "/scheduler/bin/pytest"):
            with self.subTest(launcher=launcher):
                args = [launcher]
                if "python" in launcher:
                    args.extend(["-m", "pytest"])
                args.extend(["tests", "--cov=delivery", "--cov-report", "term"])
                check = {"id": "AC1", "type": "command", "command": shlex.join(args)}
                with (
                    patch.object(
                        subprocess,
                        "run",
                        return_value=subprocess.CompletedProcess([], 0, "1 passed", ""),
                    ) as run,
                    patch.dict(
                        os.environ, PYTHONPATH="/scheduler/src", PYTEST_ADDOPTS="--cov=delivery -q"
                    ),
                ):
                    result = runtime_ac._run_command_check(
                        check, cwd=self.checkout, timeout=10, python_interpreter=interpreter
                    )
                self.assertEqual(result["status"], "PASS")
                self.assertEqual(
                    run.call_args.args[0],
                    [interpreter, "-m", "pytest", "-p", "no:cov", "-o", "addopts=", "tests"],
                )
                env = run.call_args.kwargs["env"]
                self.assertEqual(env["PATH"].split(os.pathsep)[0], str(Path(interpreter).parent))
                self.assertEqual(env["VIRTUAL_ENV"], str(self.checkout / ".venv"))
                self.assertEqual(env["PYTHONPATH"], os.pathsep.join(("src", ".")))
                self.assertEqual(env["PYTEST_ADDOPTS"], "-q")

    def test_recheck_uses_installed_repository_for_child_process_outside_worktree(self):
        environment = self.checkout / ".venv"
        venv.EnvBuilder(with_pip=True, symlinks=True).create(environment)
        interpreter = str(environment / "bin/python")
        # Build a local repository wheel without a build backend or network access.
        wheel = self.root / "runtime_delivery-1.0-py3-none-any.whl"
        metadata = "runtime_delivery-1.0.dist-info"
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("runtime_delivery/__init__.py", "DELIVERED = True\n")
            archive.writestr(
                f"{metadata}/METADATA",
                "Metadata-Version: 2.1\nName: runtime_delivery\nVersion: 1.0\n",
            )
            archive.writestr(
                f"{metadata}/WHEEL",
                "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            )
            archive.writestr(f"{metadata}/RECORD", "")
        subprocess.run(
            [interpreter, "-m", "pip", "install", "--no-index", str(wheel)],
            check=True,
            capture_output=True,
            text=True,
        )
        child = (
            "import json, sys, runtime_delivery; "
            "print(json.dumps([sys.executable, sys.prefix, runtime_delivery.__file__, "
            "runtime_delivery.DELIVERED]))"
        )
        spec = runtime_ac.author_issue_spec(
            "owner/repo#1", "## Acceptance Criteria\n- Named test: `tests/test_delivery.py`.\n"
        )
        spec["acceptance_criteria"][0]["checks"][0]["command"] = shlex.join(
            ["python3", "check_child.py"]
        )
        spec["acceptance_criteria"][0]["evidence_required"] = ["command_output"]
        for launcher in ("sys.executable", "python", "python3"):
            with self.subTest(launcher=launcher):
                child_launcher = (
                    "sys.executable" if launcher == "sys.executable" else repr(launcher)
                )
                parent = (
                    "import subprocess, sys; "
                    f"subprocess.run([{child_launcher}, '-c', {child!r}], "
                    f"cwd={str(self.root)!r}, check=True)"
                )
                (self.checkout / "check_child.py").write_text(parent)
                # By-name children must find the repository's interpreter even
                # when the scheduler has supplied its own active environment.
                with patch.dict(
                    os.environ,
                    PYTHONPATH="/scheduler/src",
                    VIRTUAL_ENV=sys.prefix,
                    PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
                ):
                    result = gate.recheck_merged(spec, self.checkout)
                self.assertEqual(result["result"], "PASS", result)
                self.assertEqual(result["interpreter"], interpreter)
                run = json.loads(result["transcript"])
                row = run["check_results"][0]
                self.assertEqual(row["interpreter"], interpreter)
                executable, prefix, package_path, delivered = json.loads(row["stdout_tail"])
                expected = (
                    interpreter
                    if launcher == "sys.executable"
                    else str(environment / "bin" / launcher)
                )
                self.assertEqual(executable, expected)
                self.assertEqual(prefix, str(environment))
                self.assertTrue(Path(package_path).is_relative_to(environment))
                self.assertTrue(delivered)

    def test_worktree_interpreter_preserves_repository_environment(self):
        environment = self.checkout / ".venv"
        (environment / "bin").mkdir(parents=True)
        interpreter = environment / "bin" / "python"
        interpreter.touch()
        self.assertEqual(gate._worktree_interpreter(self.checkout), str(interpreter))
        interpreter.unlink()
        with self.assertRaisesRegex(RuntimeError, "selected repository interpreter is unavailable"):
            gate._worktree_interpreter(self.checkout)

    def test_dangling_repository_environment_never_uses_another_interpreter(self):
        spec = runtime_ac.author_issue_spec(
            "owner/repo#1", "## Acceptance Criteria\n- Named test: `tests/test_delivery.py`.\n"
        )
        for name in (".venv", "venv"):
            with self.subTest(environment=name):
                checkout = self.root / f"checkout-{name}"
                checkout.mkdir()
                missing = checkout.parent / "unavailable-environment"
                environment = checkout / name
                environment.symlink_to(missing, target_is_directory=True)
                if name == ".venv":
                    # A secondary environment must not mask the broken preferred one.
                    secondary = checkout / "venv/bin/python"
                    secondary.parent.mkdir(parents=True)
                    secondary.touch()
                with (
                    patch.object(
                        subprocess, "run", return_value=subprocess.CompletedProcess([], 0)
                    ) as setup,
                    patch.object(
                        runtime_ac,
                        "run_verification",
                        return_value={
                            "gate": {"verdict": "PASS"},
                            "check_results": [{"type": "command", "status": "PASS"}],
                        },
                    ) as verify,
                ):
                    result = gate.recheck_merged(spec, checkout)
                self.assertEqual((result["result"], result["reason"]), ("UNRUNNABLE", "tool_error"))
                self.assertIsNone(result["interpreter"])
                self.assertIn(
                    "selected repository interpreter is unavailable", result["transcript"]
                )
                setup.assert_not_called()
                verify.assert_not_called()
                self.assertTrue(environment.is_symlink())
                self.assertFalse(missing.exists())

    def test_genuine_assertion_wins_over_spawned_interpreter_error(self):
        spec = runtime_ac.author_issue_spec(
            "owner/repo#1", "## Acceptance Criteria\n- Inspect the delivered behavior.\n"
        )
        run = {
            "gate": {"verdict": "FAIL"},
            "check_results": [
                {
                    "type": "command",
                    "status": "FAIL",
                    "returncode": 1,
                    "stderr_tail": (
                        "2 failed\nAssertionError: delivered behavior is wrong\n"
                        "subprocess.CalledProcessError: Command ['/opt/anaconda3/bin/python3']"
                    ),
                }
            ],
        }
        with (
            patch.object(runtime_ac, "run_verification", return_value=run),
            patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
        ):
            result = gate.recheck_merged(spec, self.checkout, merge_ci_green=True)
        self.assertEqual(result["result"], "FAIL")

    def test_environment_classification_preserves_assertion_failures(self):
        spec = runtime_ac.author_issue_spec(
            "owner/repo#1", "## Acceptance Criteria\n- Inspect the delivered behavior.\n"
        )
        environment = {
            "type": "command",
            "status": "FAIL",
            "returncode": 1,
            "stderr_tail": "2 failed\nsubprocess.CalledProcessError: Command ['/other/python3']",
        }
        assertion = {
            "type": "command",
            "status": "FAIL",
            "returncode": 1,
            "stdout_tail": "1 failed\nAssertionError: delivery is wrong",
        }
        deliberate = {
            "type": "deliberate_break",
            "status": "FAIL",
            "stdout_tail": json.dumps({"verdict": "FAIL_BROKEN", "green": environment}),
        }
        child_import = {
            **environment,
            "stderr_tail": "2 failed\nsubprocess.run([sys.executable, '-c', ...])\nModuleNotFoundError: missing dependency",
        }
        direct_import = {**environment, "stderr_tail": "2 failed\nModuleNotFoundError: product bug"}
        # A full source result can exceed the display tail even when its small
        # green evidence is sufficient to classify the existing environment hold.
        full = json.dumps(
            {"verdict": "FAIL_BROKEN", "error": None, "padding": "x" * 5000, "green": environment}
        )
        native_environment = runtime_ac._completed_result(
            {"id": "environment-proof", "type": "deliberate_break"},
            subprocess.CompletedProcess([], 1, full, ""),
            0,
        )
        self.assertGreater(len(full), runtime_ac.TAIL_CHARS)
        self.assertEqual(native_environment["deliberate_break_result"]["verdict"], "FAIL_BROKEN")
        for rows, green, expected in (
            ([environment], False, "FAIL"),
            ([environment, assertion], True, "FAIL"),
            ([deliberate], True, "UNRUNNABLE"),
            ([native_environment], True, "UNRUNNABLE"),
            ([native_environment, assertion], True, "FAIL"),
            ([child_import], True, "UNRUNNABLE"),
            ([direct_import], True, "FAIL"),
        ):
            with (
                self.subTest(rows=rows, green=green),
                patch.object(gate, "_worktree_interpreter", return_value="/repo/.venv/bin/python"),
                patch.object(
                    runtime_ac,
                    "run_verification",
                    return_value={
                        "gate": {"verdict": "FAIL"},
                        "check_results": rows,
                    },
                ),
            ):
                result = gate.recheck_merged(spec, self.checkout, merge_ci_green=green)
            self.assertEqual(result["result"], expected)
            if expected == "UNRUNNABLE":
                self.assertEqual(result["reason"], "environment_mismatch")

    def test_already_open_issue_is_not_counted_as_reopened(self):
        run, calls, _comments, _provisions, _head = self.sweep_case(issue_already_open=True)
        summary = run()
        self.assertEqual(summary["errors"], [])
        self.assertIn(["gh", "api", "repos/owner/repo/issues/1"], calls)
        self.assertFalse(any("PATCH" in call for call in calls))
        self.assertFalse(any("labels[]=runtime-ac:reopened" in call for call in calls))
        payload = self.post_merge_payloads()[0]
        self.assertFalse(payload["reopened"])
        self.assertTrue(payload["already_open"])
        self.assertEqual(gate.post_merge_summary()["reopened"], 0)
        self.assertIn("reopened 0", gate.format_post_merge_summary(gate.post_merge_summary()))

    def test_environment_mismatch_never_reopens_with_green_merge_ci(self):
        run, calls, comments, _provisions, head = self.sweep_case(merge_ci_green=True)
        verification = {
            "gate": {"verdict": "FAIL"},
            "check_results": [
                {
                    "type": "command",
                    "status": "FAIL",
                    "returncode": 1,
                    "stderr_tail": "2 failed\nsubprocess.CalledProcessError: Command ['/other/python3']",
                }
            ],
        }
        with (
            patch.object(runtime_ac, "run_verification", return_value=verification),
            patch.object(gate, "_worktree_interpreter", return_value="/repo/.venv/bin/python"),
        ):
            self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
        payload = self.post_merge_payloads()[0]
        self.assertEqual(
            (payload["result"], payload["reason"]), ("UNRUNNABLE", "environment_mismatch")
        )
        self.assertFalse(payload["reopened"])
        self.assertTrue(payload["delivery_complete"])
        self.assertEqual(comments, [])
        self.assertFalse(any("PATCH" in call for call in calls))
        query = next(call for call in calls if call[1:3] == ["api", "graphql"])
        self.assertIn("sha=" + head, query)

    # 2026-11-23, stranske/Orchestrator#1156: the local recheck of merge a133b25a failed two tests
    # that PR #1457's head had passed in all six CI shards, and reopened the issue a third time.
    ISSUE_1156_NODES = (
        "tests/test_coverage_round_1138.py::test_research_tick_handles_claim_race_and_meta_base_sha",
        "tests/test_coverage_round_1138.py::test_research_tick_treats_corrupt_meta_base_sha_as_missing",
    )

    def issue_1156_run(self):
        tail = (
            "".join(f"{node} FAILED\n" for node in self.ISSUE_1156_NODES)
            + "=========================== short test summary info ============================\n"
            + "".join(
                f"FAILED {node} - KeyError: 'active_status'\n" for node in self.ISSUE_1156_NODES
            )
            + "======================== 2 failed, 77 passed in 41.20s ========================="
        )
        return {
            "gate": {"verdict": "FAIL"},
            "check_results": [
                {"type": "command", "status": "FAIL", "returncode": 1, "stdout_tail": tail}
            ],
        }

    def collected_1156_file(self):
        tests = self.checkout / "tests"
        tests.mkdir(exist_ok=True)
        (tests / "test_coverage_round_1138.py").write_text("def test_placeholder():\n    pass\n")

    def _ci_green_merge_assertion_fail_is_ci_disagrees_not_reopened(self):
        self.collected_1156_file()
        spec = runtime_ac.author_issue_spec(
            "stranske/Orchestrator#1156",
            "## Acceptance Criteria\n- Named test: `tests/test_coverage_round_1138.py`.\n",
        )
        for green, expected in ((True, ("UNRUNNABLE", "ci_disagrees")), (False, ("FAIL", None))):
            with (
                self.subTest(merge_ci_green=green),
                patch.object(runtime_ac, "run_verification", return_value=self.issue_1156_run()),
                patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
            ):
                result = gate.recheck_merged(spec, self.checkout, merge_ci_green=green)
            # A merge whose CI was not green keeps its FAIL (non-goal: never reclassified).
            self.assertEqual((result["result"], result["reason"]), expected)
            self.assertEqual(result["failing_nodes"], sorted(self.ISSUE_1156_NODES))
            if green:
                self.assertEqual(result["ci_disagrees"], "ci_passed_nodes")
        self.assertIn("ci_disagrees", gate.UNRUNNABLE_REASONS)
        # Said on the issue with its transcript, unlike the runner-side reasons.
        self.assertNotIn("ci_disagrees", gate.RUNNER_SIDE_UNRUNNABLE)

    def test_ci_green_merge_with_unnamed_or_uncollected_nodes_keeps_fail(self):
        spec = runtime_ac.author_issue_spec(
            "owner/repo#1", "## Acceptance Criteria\n- Inspect the delivered behavior.\n"
        )
        named_one_of_two = {
            "gate": {"verdict": "FAIL"},
            "check_results": [
                {
                    "type": "command",
                    "status": "FAIL",
                    "returncode": 1,
                    "stdout_tail": f"FAILED {self.ISSUE_1156_NODES[0]} - KeyError\n2 failed",
                }
            ],
        }
        # Case 1: every node is named, but its file is absent from the merged tree, so CI's
        # collection is unknown.
        with (
            patch.object(runtime_ac, "run_verification", return_value=self.issue_1156_run()),
            patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
        ):
            uncollected = gate.recheck_merged(spec, self.checkout, merge_ci_green=True)
        self.assertEqual((uncollected["result"], uncollected["reason"]), ("FAIL", None))
        self.assertEqual(uncollected["failing_nodes"], sorted(self.ISSUE_1156_NODES))

        # Case 2: the file IS collected by CI, but pytest reports 2 failed with only 1 named node.
        # `_failed_nodes` must reject the incomplete set so FAIL is retained even when `_ci_collects`
        # passes for the named file.
        self.collected_1156_file()
        self.assertTrue(gate._ci_collects(self.checkout, self.ISSUE_1156_NODES[0]))
        with (
            patch.object(runtime_ac, "run_verification", return_value=named_one_of_two),
            patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
        ):
            incomplete = gate.recheck_merged(spec, self.checkout, merge_ci_green=True)
        self.assertEqual((incomplete["result"], incomplete["reason"]), ("FAIL", None))
        self.assertIsNone(incomplete["failing_nodes"])

    def _run_for_nodes(self, nodes):
        tail = (
            "".join(f"FAILED {node} - AssertionError: boom\n" for node in nodes)
            + f"======================== {len(nodes)} failed, 1 passed in 1.00s ========================="
        )
        return {
            "gate": {"verdict": "FAIL"},
            "check_results": [
                {"type": "command", "status": "FAIL", "returncode": 1, "stdout_tail": tail}
            ],
        }

    def _age_first_post_merge_receipt(self, *, remove_transcript: bool = False):
        with feedback._conn() as conn:
            (raw,) = conn.execute(
                "SELECT payload_json FROM completion_events "
                "WHERE producer='runtime_ac_gate' AND phase='post_merge_recheck'"
            ).fetchone()
            payload = json.loads(raw)
            if remove_transcript:
                transcript = Path(str(payload["runtime_ac_post_merge"]["transcript_path"]))
                transcript.unlink(missing_ok=True)
            payload["runtime_ac_post_merge"]["merge_sha"] = "0" * 40
            conn.execute(
                "UPDATE completion_events SET event_id='event:post-merge-recheck:earlier', "
                "payload_json=? WHERE producer='runtime_ac_gate' "
                "AND phase='post_merge_recheck'",
                (json.dumps(payload),),
            )

    def _repeat_failure_same_nodes_never_reopens_twice(self):
        run, calls, comments, _provisions, head = self.sweep_case(merge_ci_green=True)
        # The failing file is NOT in the merged tree: whether CI ran the node is unknown, so the
        # first recheck keeps its FAIL and reopens the issue once.
        verification = self.issue_1156_run()
        with (
            patch.object(runtime_ac, "run_verification", return_value=verification),
            patch.object(gate, "_worktree_interpreter", return_value="/repo/.venv/bin/python"),
        ):
            self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
            first = self.post_merge_payloads()[0]
            self.assertEqual((first["result"], first["reopened"]), ("FAIL", True))
            self.assertEqual(first["failing_nodes"], sorted(self.ISSUE_1156_NODES))
            self.assertEqual(sum("PATCH" in call for call in calls), 1)
            # A later merge for the same issue: move the first receipt to an earlier merge's identity.
            self._age_first_post_merge_receipt()
            self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
        second = next(p for p in self.post_merge_payloads() if p["merge_sha"] == head)
        self.assertEqual(
            (second["result"], second["reason"], second["ci_disagrees"]),
            ("UNRUNNABLE", "ci_disagrees", "repeat_failure"),
        )
        self.assertFalse(second["reopened"])
        self.assertTrue(second["delivery_complete"])
        self.assertEqual(sum("PATCH" in call for call in calls), 1)  # never a second reopen
        self.assertEqual(sum("labels[]=runtime-ac:reopened" in call for call in calls), 1)
        # The transcript is still said on the issue, with the cause named.
        self.assertTrue(any("ci_disagrees, repeat_failure" in c["body"] for c in comments))
        line = gate.format_post_merge_summary(gate.post_merge_summary())
        self.assertIn("unrunnable 1 (ci_disagrees 1)", line)

    def test_failed_nodes_keeps_full_parametrize_id_with_spaces(self):
        node_ab = "tests/test_spaced.py::test_case[a b]"
        node_ac = "tests/test_spaced.py::test_case[a c]"
        summary_row = {
            "stdout_tail": (
                f"{node_ab} FAILED [ 50%]\n"
                f"FAILED {node_ab} - AssertionError: expected x - y\n"
                "1 failed, 1 passed\n"
            )
        }
        other_row = {
            "stdout_tail": (
                f"{node_ac} FAILED [ 50%]\n"
                f"FAILED {node_ac} - AssertionError: different\n"
                "1 failed, 1 passed\n"
            )
        }
        self.assertEqual(gate._failed_nodes(summary_row), {node_ab})
        self.assertEqual(gate._failed_nodes(other_row), {node_ac})
        self.assertEqual(
            gate._failed_nodes({"stdout_tail": f"FAILED {node_ab}   \n1 failed\n"}),
            {node_ab},
        )
        # Distinct spaced parametrize failures on an uncollected file must not collide as a repeat.
        run, calls, _comments, _provisions, head = self.sweep_case(merge_ci_green=True)
        with (
            patch.object(
                runtime_ac,
                "run_verification",
                side_effect=[self._run_for_nodes([node_ab]), self._run_for_nodes([node_ac])],
            ),
            patch.object(gate, "_worktree_interpreter", return_value="/repo/.venv/bin/python"),
        ):
            self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
            self._age_first_post_merge_receipt()
            self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
        second = next(p for p in self.post_merge_payloads() if p["merge_sha"] == head)
        self.assertEqual(
            (second["result"], second["reason"], second["reopened"]), ("FAIL", None, True)
        )
        self.assertEqual(sum("PATCH" in call for call in calls), 2)

    def test_failed_nodes_keeps_a_separator_inside_a_parametrize_id(self):
        # " - " inside the brackets is part of the ID; only the one after "]" starts the message.
        node_ab = "tests/test_spaced.py::test_case[a - b]"
        node_ac = "tests/test_spaced.py::test_case[a - c]"
        first = {"stdout_tail": f"FAILED {node_ab} - KeyError: 'x'\n1 failed\n"}
        rerun = {"stdout_tail": f"FAILED {node_ac} - KeyError: 'x'\n1 failed\n"}
        self.assertEqual(gate._failed_nodes(first), {node_ab})
        self.assertEqual(gate._failed_nodes(rerun), {node_ac})
        self.assertNotEqual(gate._failed_nodes(first), gate._failed_nodes(rerun))
        verbose = {"stdout_tail": f"{node_ab} FAILED [ 50%]\n1 failed\n"}
        self.assertEqual(gate._failed_nodes(verbose), {node_ab})
        spaced_path = "tests/my dir/test_x.py::test_case[a - b]"
        row = {"stdout_tail": f"FAILED {spaced_path} - assert 1 == 2\n1 failed\n"}
        self.assertEqual(gate._failed_nodes(row), {spaced_path})
        self.assertEqual(
            gate._failed_nodes({"stdout_tail": f"FAILED {node_ab}\n1 failed\n"}), {node_ab}
        )

    def test_previous_failure_reports_history_read_error_and_keeps_fail(self):
        spec = runtime_ac.author_issue_spec(
            "owner/repo#1", "## Acceptance Criteria\n- Inspect the delivered behavior.\n"
        )
        stderr = io.StringIO()
        with (
            patch.object(
                feedback, "_conn", side_effect=sqlite3.OperationalError("database is locked")
            ),
            redirect_stderr(stderr),
        ):
            self.assertFalse(gate._previous_failure("owner/repo#1", set(self.ISSUE_1156_NODES)))
        self.assertIn("post-merge history read failed", stderr.getvalue())
        self.assertIn("database is locked", stderr.getvalue())

        stderr = io.StringIO()
        with (
            patch.object(runtime_ac, "run_verification", return_value=self.issue_1156_run()),
            patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
            patch.object(
                feedback, "_conn", side_effect=sqlite3.OperationalError("history unavailable")
            ),
            redirect_stderr(stderr),
        ):
            result = gate.recheck_merged(spec, self.checkout, merge_ci_green=True)
        self.assertEqual((result["result"], result["reason"]), ("FAIL", None))
        self.assertIn("history unavailable", stderr.getvalue())

    def test_repeat_failure_prefers_complete_transcript_over_truncated_stored_nodes(self):
        short_two = [f"tests/test_trunc.py::test_{i:02d}" for i in range(2)]
        thirty_three = [f"tests/test_trunc.py::test_{i:02d}" for i in range(33)]
        first_thirty_two = thirty_three[:32]
        long_node = "tests/test_trunc.py::test_" + ("x" * 260)
        self.assertGreater(len(long_node), feedback.MAX_COMPLETION_STRING_CHARS)
        long_prefix = long_node[: feedback.MAX_COMPLETION_STRING_CHARS]

        cases = (
            (
                "same_33_nodes_from_transcript",
                thirty_three,
                thirty_three,
                False,
                "UNRUNNABLE",
                False,
            ),
            (
                "same_long_node_from_transcript",
                [long_node],
                [long_node],
                False,
                "UNRUNNABLE",
                False,
            ),
            (
                "33_then_first_32_with_transcript",
                thirty_three,
                first_thirty_two,
                False,
                "FAIL",
                True,
            ),
            (
                "33_then_first_32_missing_transcript",
                thirty_three,
                first_thirty_two,
                True,
                "FAIL",
                True,
            ),
            (
                "long_then_256_prefix_missing_transcript",
                [long_node],
                [long_prefix],
                True,
                "FAIL",
                True,
            ),
            ("two_short_control_with_transcript", short_two, short_two, False, "UNRUNNABLE", False),
            (
                "two_short_control_missing_transcript",
                short_two,
                short_two,
                True,
                "UNRUNNABLE",
                False,
            ),
        )
        for (
            name,
            first_nodes,
            second_nodes,
            drop_transcript,
            expected_result,
            expected_reopen,
        ) in cases:
            with self.subTest(case=name):
                self.doCleanups()
                self.setUp()
                run, calls, _comments, _provisions, head = self.sweep_case(merge_ci_green=True)
                with (
                    patch.object(
                        runtime_ac,
                        "run_verification",
                        side_effect=[
                            self._run_for_nodes(first_nodes),
                            self._run_for_nodes(second_nodes),
                        ],
                    ),
                    patch.object(
                        gate, "_worktree_interpreter", return_value="/repo/.venv/bin/python"
                    ),
                ):
                    self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
                    first = self.post_merge_payloads()[0]
                    self.assertEqual((first["result"], first["reopened"]), ("FAIL", True))
                    self._age_first_post_merge_receipt(remove_transcript=drop_transcript)
                    self.assertEqual(_counts(run()), {"rechecked": 1, "errors": []})
                second = next(p for p in self.post_merge_payloads() if p["merge_sha"] == head)
                self.assertEqual(second["result"], expected_result)
                self.assertEqual(second["reopened"], expected_reopen)
                if expected_result == "UNRUNNABLE":
                    self.assertEqual(
                        (second["reason"], second["ci_disagrees"]),
                        ("ci_disagrees", "repeat_failure"),
                    )
                    self.assertEqual(sum("PATCH" in call for call in calls), 1)
                else:
                    self.assertIsNone(second["reason"])
                    self.assertEqual(sum("PATCH" in call for call in calls), 2)


def _run_post_merge_case(method_name: str) -> None:
    case = PostMergeBreakTests(method_name)
    try:
        case.setUp()
        try:
            getattr(case, method_name)()
        finally:
            case.tearDown()
    finally:
        case.doCleanups()


def test_ci_green_merge_assertion_fail_is_ci_disagrees_not_reopened() -> None:
    _run_post_merge_case("_ci_green_merge_assertion_fail_is_ci_disagrees_not_reopened")


def test_repeat_failure_same_nodes_never_reopens_twice() -> None:
    _run_post_merge_case("_repeat_failure_same_nodes_never_reopens_twice")
