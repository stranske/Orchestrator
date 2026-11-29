"""Post-merge rechecks consume real local_verify verdicts through the shared runner."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
import venv
import zipfile
from contextlib import contextmanager
from importlib import metadata
from pathlib import Path
from unittest.mock import patch

import backlog
import durability_sweep
import feedback
import provision
import runtime_ac
import runtime_ac_gate as gate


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
    ):
        spec, head = self.merged_spec(delivered=delivered, hollow=hollow)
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
            self.assertEqual((actual_target, actual_head), (target, head))
            provisions.append(actual_head)
            yield self.checkout

        self.enterContext(patch.object(provision, "temporary_exact_head_worktree", provider))

        def gh(args):
            calls.append(args)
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
                        self.assertEqual(run(), {"rechecked": 1, "errors": []})
                        with feedback._conn() as conn:
                            conn.execute(
                                "UPDATE completion_events SET payload_json=? "
                                "WHERE producer='runtime_ac_gate' AND phase='post_merge_recheck'",
                                (payload,),
                            )
                        self.assertEqual(run(), {"rechecked": 1, "errors": []})
                        self.assertEqual(provisions, [head, head])
                        self.assertTrue(case.post_merge_payloads()[0]["delivery_complete"])
                        self.assertEqual(run(), {"rechecked": 0, "errors": []})
                        self.assertEqual(provisions, [head, head])
                        self.assertEqual(len(comments), 1)
                finally:
                    case.doCleanups()

    def test_real_broken_merge_comments_reopens_and_delivers_once(self):
        run, calls, comments, provisions, head = self.sweep_case()
        self.assertEqual(run(), {"rechecked": 1, "errors": []})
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
        self.assertEqual(run(), {"rechecked": 0, "errors": []})
        self.assertEqual(self.post_merge_payloads(), payloads)
        self.assertEqual(provisions, [head])
        self.assertEqual(len(comments), 1)
        self.assertEqual(sum("PATCH" in call for call in calls), 1)
        self.assertEqual(sum("labels[]=runtime-ac:reopened" in call for call in calls), 1)

    def test_real_broken_merge_with_reopen_off_only_comments(self):
        run, calls, comments, provisions, head = self.sweep_case(reopen=False)
        self.assertEqual(run(), {"rechecked": 1, "errors": []})
        self.assertEqual(run(), {"rechecked": 0, "errors": []})
        self.assertEqual(len(comments), 1)
        self.assertTrue(comments[0]["body"].startswith(f"runtime-AC post-merge FAIL on {head}"))
        self.assertEqual(provisions, [head])
        self.assertFalse(any("PATCH" in call for call in calls))
        self.assertFalse(any("labels[]=runtime-ac:reopened" in call for call in calls))
        payloads = self.post_merge_payloads()
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["result"], "FAIL")
        self.assertFalse(payloads[0]["reopened"])

    def test_real_hollow_break_comments_once_and_never_reopens(self):
        run, calls, comments, provisions, head = self.sweep_case(delivered=True, hollow=True)
        self.assertEqual(run(), {"rechecked": 1, "errors": []})
        self.assertEqual(run(), {"rechecked": 0, "errors": []})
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
        self.assertEqual(run(), {"rechecked": 1, "errors": []})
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
        self.assertEqual(run(), {"rechecked": 1, "errors": []})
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
        self.assertEqual(run(), {"rechecked": 0, "errors": []})
        self.assertTrue(self.post_merge_payloads()[0]["delivery_complete"])
        self.assertEqual(run(), {"rechecked": 0, "errors": []})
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

        self.assertEqual(run(), {"rechecked": 0, "errors": []})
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
        self.assertEqual(run(), {"rechecked": 0, "errors": []})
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

        self.assertEqual(run(), {"rechecked": 0, "errors": []})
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
        self.assertEqual(run(), {"rechecked": 0, "errors": []})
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
            self.assertEqual(run(), {"rechecked": 1, "errors": []})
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


ISSUE_1156_FAILING_NODES = [
    "tests/test_coverage_round_1138.py::test_research_tick_handles_claim_race_and_meta_base_sha",
    "tests/test_coverage_round_1138.py::test_research_tick_treats_corrupt_meta_base_sha_as_missing",
]

# 2026-11-23 stranske/Orchestrator#1156 (PR #1457, merge commit a133b25a) post-merge transcript shape.
ISSUE_1156_STDOUT_TAIL = (
    "..F......................                                [100%]\n\n"
    "=================================== FAILURES ===================================\n"
    "___________ test_research_tick_handles_claim_race_and_meta_base_sha ____________\n\n"
    "    def test_research_tick_handles_claim_race_and_meta_base_sha(\n"
    "        monkeypatch, isolated_runtime, tmp_path\n"
    "    ):\n"
    "        out = tick.research_tick([], {}, dry_run=False, env=os.environ.copy())\n"
    '>       assert out["planned"][0]["active_status"] == "blocked_by_claim"\n'
    "E       IndexError: list index out of range\n\n"
    "tests/test_coverage_round_1138.py:608: IndexError\n"
    "__________ test_research_tick_treats_corrupt_meta_base_sha_as_missing __________\n\n"
    "    def test_research_tick_treats_corrupt_meta_base_sha_as_missing(\n"
    "        monkeypatch, isolated_runtime\n"
    "    ):\n"
    "        out = tick.research_tick(\n"
    "            [], {}, dry_run=False, env=os.environ.copy(), prepare_fn=lambda *_a, **_k: {}\n"
    "        )\n"
    '>       assert out["planned"][0]["active_status"] == "launched"\n'
    "E       KeyError: 'active_status'\n\n"
    "tests/test_coverage_round_1138.py:1249: KeyError\n"
    "=========================== short test summary info ============================\n"
    f"FAILED {ISSUE_1156_FAILING_NODES[0]}\n"
    f"FAILED {ISSUE_1156_FAILING_NODES[1]}\n"
    "========================= 2 failed, 77 passed"
)


def _init_post_merge_fixture_repo(
    root: Path, monkeypatch, *, slow_marker: bool = False
) -> tuple[Path, str]:
    monkeypatch.setenv("ORCH_STATE_DIR", str(root / "state"))
    monkeypatch.setenv("ORCH_LOCAL_RUNTIME", str(root / "runtime"))
    monkeypatch.setenv("ORCH_FEEDBACK_DB", str(root / "brain.db"))
    monkeypatch.setenv("ORCH_CAPABILITIES_PATH", str(root / "ledger.jsonl"))
    monkeypatch.setenv("ORCH_RUNTIME_AC_ALLOW_COMMANDS", "1")
    monkeypatch.setenv("ORCH_WORKTREE_GIT_REFUSAL_LOG", str(root / "refusals.jsonl"))
    monkeypatch.setattr(feedback, "DB_PATH", root / "brain.db")

    checkout = root / "checkout"
    checkout.mkdir()
    for cmd in (
        ("init", "-q"),
        ("config", "user.name", "Test"),
        ("config", "user.email", "test@example.invalid"),
    ):
        subprocess.check_output(["git", "-C", str(checkout), *cmd], text=True)

    workflows = checkout / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(
        "name: CI\non:\n  push:\n    branches: [main]\njobs:\n  test:\n    steps:\n      - run: python3 src/verify.py\n",
        encoding="utf-8",
    )
    config_dir = checkout / "config"
    config_dir.mkdir()
    (config_dir / "test-shards.json").write_text(
        json.dumps({"shards": [["tests/test_coverage_round_1138.py"]]}),
        encoding="utf-8",
    )
    tests_dir = checkout / "tests"
    tests_dir.mkdir()
    marker_prefix = "import pytest\n\n@pytest.mark.slow\n" if slow_marker else ""
    (tests_dir / "test_coverage_round_1138.py").write_text(
        marker_prefix
        + "def test_research_tick_handles_claim_race_and_meta_base_sha():\n"
        + "    assert True\n\n"
        + "def test_research_tick_treats_corrupt_meta_base_sha_as_missing():\n"
        + "    assert True\n",
        encoding="utf-8",
    )
    subprocess.check_output(["git", "-C", str(checkout), "add", "."], text=True)
    subprocess.check_output(
        ["git", "-C", str(checkout), "commit", "-qm", "merge commit"], text=True
    )
    head = subprocess.check_output(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True
    ).strip()
    return checkout, head


def _issue_1156_verification(*, check_type: str = "command") -> dict:
    if check_type == "deliberate_break":
        row = {
            "id": "AC1-BREAK",
            "type": "deliberate_break",
            "status": "FAIL",
            "returncode": 1,
            "deliberate_break_result": runtime_ac.bounded_deliberate_break_result(
                {
                    "verdict": "FAIL_BROKEN",
                    "error": None,
                    "green": {
                        "returncode": 1,
                        "stdout_tail": ISSUE_1156_STDOUT_TAIL,
                        "stderr_tail": "",
                    },
                }
            ),
        }
    else:
        row = {
            "id": "AC1-TEST1",
            "type": "command",
            "status": "FAIL",
            "reason": "command exited 1",
            "command": "python3 -m pytest -p no:cov tests/test_coverage_round_1138.py",
            "returncode": 1,
            "stdout_tail": ISSUE_1156_STDOUT_TAIL,
            "stderr_tail": "",
        }
    return {
        "verification_id": "stranske-orchestrator-1457",
        "target": "stranske/Orchestrator#1457",
        "gate": {"verdict": "FAIL"},
        "check_results": [
            row,
            {
                "id": "AC2-TEST1",
                "type": "command",
                "status": "PASS",
                "returncode": 0,
                "stdout_tail": "1 passed in 0.40s",
                "stderr_tail": "",
            },
            {
                "id": "AC3-MANUAL",
                "type": "manual",
                "status": "NEEDS_REVIEW",
                "reason": "manual evidence must be supplied externally",
            },
        ],
    }


def test_ci_green_merge_assertion_fail_is_ci_disagrees_not_reopened(tmp_path, monkeypatch):
    checkout, head = _init_post_merge_fixture_repo(tmp_path, monkeypatch)
    spec = runtime_ac.author_issue_spec(
        "stranske/Orchestrator#1156",
        "## Acceptance Criteria\n- [ ] Named test `tests/test_coverage_round_1138.py` passes.\n",
        target="stranske/Orchestrator#1457",
    )
    assert ISSUE_1156_STDOUT_TAIL.endswith("2 failed, 77 passed")
    assert "ci_disagrees" in gate.UNRUNNABLE_REASONS
    assert "ci_disagrees" not in gate.RUNNER_SIDE_UNRUNNABLE

    with (
        patch.object(runtime_ac, "run_verification", return_value=_issue_1156_verification()),
        patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
    ):
        result = gate.recheck_merged(spec, checkout, merge_ci_green=True)
        non_green = gate.recheck_merged(spec, checkout, merge_ci_green=False)
    assert result["result"] == "UNRUNNABLE", result
    assert result["reason"] == "ci_disagrees", result
    assert result["failing_nodes"] == ISSUE_1156_FAILING_NODES
    assert non_green["result"] == "FAIL" and non_green["reason"] is None

    with (
        patch.object(
            runtime_ac,
            "run_verification",
            return_value=_issue_1156_verification(check_type="deliberate_break"),
        ),
        patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
    ):
        break_result = gate.recheck_merged(spec, checkout, merge_ci_green=True)
    assert break_result["result"] == "UNRUNNABLE" and break_result["reason"] == "ci_disagrees"

    spec_dir = tmp_path / "specs"
    spec_dir.mkdir()
    gate.spec_path("stranske/Orchestrator#1457", spec_dir=spec_dir).write_text(
        json.dumps(spec), encoding="utf-8"
    )
    monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")
    monkeypatch.setenv("ORCH_RUNTIME_AC_REOPEN", "1")
    monkeypatch.setattr(backlog, "SUPPORTED_REPOS", ["stranske/Orchestrator"])
    monkeypatch.setattr(
        durability_sweep,
        "_merged_verifier_candidates",
        lambda: {("stranske/Orchestrator", 1457): {"fixture"}},
    )

    @contextmanager
    def provider(actual_target, actual_head):
        assert (actual_target, actual_head) == ("stranske/Orchestrator#1457", head)
        yield checkout

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", provider)
    calls, comments = [], []

    def gh(args):
        calls.append(args)
        if args[1:3] == ["api", "graphql"]:
            return {
                "data": {
                    "repository": {
                        "object": {
                            "oid": head,
                            "statusCheckRollup": {"state": "SUCCESS"},
                        }
                    }
                }
            }, None
        if args[1:3] == ["pr", "view"]:
            return {
                "state": "MERGED",
                "mergeCommit": {"oid": head},
                "closingIssuesReferences": [{"number": 1156}],
            }, None
        if "--slurp" in args:
            return [comments], None
        if "POST" in args and args[4].endswith("/comments"):
            comments.append({"body": args[-1].removeprefix("body=")})
            return {}, None
        return {"state": "closed"}, None

    with (
        patch.object(runtime_ac, "run_verification", return_value=_issue_1156_verification()),
        patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
    ):
        sweep_out = durability_sweep._post_merge_rechecks(
            dry_run=False, gh=gh, now=1795446025, spec_dir=spec_dir
        )
    assert sweep_out == {"rechecked": 1, "errors": []}
    assert len(comments) == 1
    assert comments[0]["body"].startswith(f"runtime-AC post-merge UNRUNNABLE on {head}")
    assert "2 failed, 77 passed" in comments[0]["body"]
    assert not any("PATCH" in call for call in calls)
    assert not any("labels[]=runtime-ac:reopened" in call for call in calls)

    summary = gate.post_merge_summary()
    assert summary["unrunnable"] == 1
    assert summary["reopened"] == 0
    assert summary["unrunnable_reasons"] == {"ci_disagrees": 1}
    assert "unrunnable 1 (ci_disagrees 1)" in gate.format_post_merge_summary(summary)


def test_repeat_failure_same_nodes_never_reopens_twice(tmp_path, monkeypatch):
    # `@pytest.mark.slow` is excluded by fleet CI's marker expression, so `recheck_merged`
    # cannot tell from `merge_ci_green=True` whether CI ran the failing node: the first
    # merge keeps FAIL and reopens once; the second merge on the same issue + failing-node
    # set is recorded as UNRUNNABLE (`ci_disagrees`, `repeat_failure`) and never reopens again.
    checkout, sha1 = _init_post_merge_fixture_repo(tmp_path, monkeypatch, slow_marker=True)
    (checkout / "README.md").write_text("second delivery\n", encoding="utf-8")
    subprocess.check_output(["git", "-C", str(checkout), "add", "README.md"], text=True)
    subprocess.check_output(
        ["git", "-C", str(checkout), "commit", "-qm", "second merge commit"], text=True
    )
    sha2 = subprocess.check_output(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True
    ).strip()

    spec_dir = tmp_path / "specs"
    spec_dir.mkdir()
    for pr_num in (1380, 1457):
        spec = runtime_ac.author_issue_spec(
            "stranske/Orchestrator#1156",
            "## Acceptance Criteria\n- [ ] Named test `tests/test_coverage_round_1138.py` passes.\n",
            target=f"stranske/Orchestrator#{pr_num}",
        )
        gate.spec_path(f"stranske/Orchestrator#{pr_num}", spec_dir=spec_dir).write_text(
            json.dumps(spec), encoding="utf-8"
        )

    monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")
    monkeypatch.setenv("ORCH_RUNTIME_AC_REOPEN", "1")
    monkeypatch.setattr(backlog, "SUPPORTED_REPOS", ["stranske/Orchestrator"])

    active_candidates: dict[tuple[str, int], set[str]] = {}
    monkeypatch.setattr(
        durability_sweep, "_merged_verifier_candidates", lambda: dict(active_candidates)
    )
    merge_shas = {1380: sha1, 1457: sha2}

    @contextmanager
    def provider(actual_target, actual_head):
        pr_num = int(actual_target.split("#", 1)[1])
        assert actual_head == merge_shas[pr_num]
        subprocess.check_output(
            ["git", "-C", str(checkout), "checkout", "-q", actual_head], text=True
        )
        yield checkout

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", provider)
    calls, comments = [], []

    def gh(args):
        calls.append(args)
        if args[1:3] == ["api", "graphql"]:
            oid = next(part.removeprefix("sha=") for part in args if part.startswith("sha="))
            return {
                "data": {
                    "repository": {
                        "object": {
                            "oid": oid,
                            "statusCheckRollup": {"state": "SUCCESS"},
                        }
                    }
                }
            }, None
        if args[1:3] == ["pr", "view"]:
            pr_num = int(args[3])
            return {
                "state": "MERGED",
                "mergeCommit": {"oid": merge_shas[pr_num]},
                "closingIssuesReferences": [{"number": 1156}],
            }, None
        if "--slurp" in args:
            return [comments], None
        if args == ["gh", "api", "repos/stranske/Orchestrator/issues/1156"]:
            return {"state": "closed"}, None
        if "POST" in args and args[4].endswith("/comments"):
            comments.append({"body": args[-1].removeprefix("body=")})
            return {}, None
        return {}, None

    with (
        patch.object(runtime_ac, "run_verification", return_value=_issue_1156_verification()),
        patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
    ):
        active_candidates[("stranske/Orchestrator", 1380)] = {"fixture"}
        first = durability_sweep._post_merge_rechecks(
            dry_run=False, gh=gh, now=1794725420, spec_dir=spec_dir
        )
        assert first == {"rechecked": 1, "errors": []}
        assert sum("PATCH" in call for call in calls) == 1

        active_candidates[("stranske/Orchestrator", 1457)] = {"fixture"}
        second = durability_sweep._post_merge_rechecks(
            dry_run=False, gh=gh, now=1795446025, spec_dir=spec_dir
        )
        assert second == {"rechecked": 1, "errors": []}

    # First FAIL reopened once; second FAIL on the same issue + failing nodes did NOT reopen.
    assert sum("PATCH" in call for call in calls) == 1
    assert sum("labels[]=runtime-ac:reopened" in call for call in calls) == 1
    assert len(comments) == 2
    assert comments[0]["body"].startswith(f"runtime-AC post-merge FAIL on {sha1}")
    assert comments[1]["body"].startswith(f"runtime-AC post-merge UNRUNNABLE on {sha2}")

    with feedback._conn() as conn:
        rows = conn.execute(
            "SELECT validation_status, payload_json FROM completion_events "
            "WHERE producer='runtime_ac_gate' AND phase='post_merge_recheck' "
            "ORDER BY rowid"
        ).fetchall()
    assert [r[0] for r in rows] == ["accepted", "accepted"]
    first_event = json.loads(rows[0][1])["runtime_ac_post_merge"]
    second_event = json.loads(rows[1][1])["runtime_ac_post_merge"]
    assert first_event["result"] == "FAIL" and first_event["reopened"] is True
    assert second_event["result"] == "UNRUNNABLE"
    assert second_event["reason"] == "ci_disagrees"
    assert second_event["detail"] == "repeat_failure"
    assert second_event["reopened"] is False

    summary = gate.post_merge_summary()
    assert summary["failed"] == 1
    assert summary["reopened"] == 1
    assert summary["unrunnable"] == 1
    assert summary["unrunnable_reasons"] == {"ci_disagrees": 1}
    assert "unrunnable 1 (ci_disagrees 1)" in gate.format_post_merge_summary(summary)

    # A different failing node set on the same issue still returns FAIL.
    different_output = ISSUE_1156_STDOUT_TAIL.replace(
        ISSUE_1156_FAILING_NODES[1],
        "tests/test_coverage_round_1138.py::test_brand_new_regression",
    )
    different_verification = _issue_1156_verification()
    different_verification["check_results"][0]["stdout_tail"] = different_output
    spec_next = runtime_ac.author_issue_spec(
        "stranske/Orchestrator#1156",
        "## Acceptance Criteria\n- [ ] Named test `tests/test_coverage_round_1138.py` passes.\n",
        target="stranske/Orchestrator#1467",
    )
    with (
        patch.object(runtime_ac, "run_verification", return_value=different_verification),
        patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
    ):
        different_result = gate.recheck_merged(spec_next, checkout, merge_ci_green=True)
    assert different_result["result"] == "FAIL"

    # Historical pre-field completion_events rows (transcript_path + transcript_hash only)
    # also prevent reopening a second time on the same failing-node set when merge CI is green,
    # while non-green merges always retain FAIL.
    with feedback._conn() as conn:
        conn.execute("DELETE FROM completion_events WHERE event_id != ?", ("event:none",))
    legacy_payload = {
        k: v
        for k, v in first_event.items()
        if k not in {"failing_nodes", "failing_nodes_hash", "detail"}
    }
    feedback.record_completion_event(
        "runtime-ac-post-merge:legacy-1156",
        event_type="verification",
        phase="post_merge_recheck",
        producer="runtime_ac_gate",
        event_id="event:post-merge-recheck:legacy-1156",
        status="completed",
        payload={"runtime_ac_post_merge": legacy_payload},
    )
    with (
        patch.object(runtime_ac, "run_verification", return_value=_issue_1156_verification()),
        patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
    ):
        legacy_repeat = gate.recheck_merged(spec_next, checkout, merge_ci_green=True)
        non_green_repeat = gate.recheck_merged(spec_next, checkout, merge_ci_green=False)
    assert legacy_repeat["result"] == "UNRUNNABLE"
    assert legacy_repeat["reason"] == "ci_disagrees"
    assert legacy_repeat["detail"] == "repeat_failure"
    assert non_green_repeat["result"] == "FAIL"
    assert non_green_repeat["reason"] is None


def test_ci_green_without_running_failing_node_retains_fail(tmp_path, monkeypatch):
    spec = runtime_ac.author_issue_spec(
        "stranske/Orchestrator#1156",
        "## Acceptance Criteria\n- [ ] Named test `tests/test_coverage_round_1138.py` passes.\n",
        target="stranske/Orchestrator#1457",
    )

    cases = [
        ("missing_workflows", None),
        (
            "comment_and_pip_mention_only",
            "name: Lint\non:\n  push:\n    branches: [main]\njobs:\n  lint:\n    steps:\n"
            "      - run: |\n          # pytest tests/test_coverage_round_1138.py\n"
            "          python -m pip install pytest\n          echo pytest\n",
        ),
        (
            "non_push_workflow_only",
            "name: Manual\non:\n  workflow_dispatch:\njobs:\n  test:\n    steps:\n"
            "      - run: pytest tests/test_coverage_round_1138.py\n",
        ),
        (
            "path_filtered_push",
            "name: CI\non:\n  push:\n    paths:\n      - 'docs/**'\njobs:\n  test:\n    steps:\n"
            "      - run: pytest\n",
        ),
        (
            "different_test_target",
            "name: CI\non:\n  push:\n    branches: [main]\njobs:\n  test:\n    steps:\n"
            "      - run: pytest tests/test_unrelated.py\n",
        ),
        (
            "filtered_with_k",
            "name: CI\non:\n  push:\n    branches: [main]\njobs:\n  test:\n    steps:\n"
            "      - run: pytest -k unrelated tests/\n",
        ),
    ]
    for label, workflow_text in cases:
        case_root = tmp_path / label
        case_root.mkdir()
        checkout, _head = _init_post_merge_fixture_repo(case_root, monkeypatch)
        wf_dir = checkout / ".github" / "workflows"
        if workflow_text is None:
            for child in wf_dir.iterdir():
                child.unlink()
            wf_dir.rmdir()
        else:
            (wf_dir / "ci.yml").write_text(workflow_text, encoding="utf-8")
        with (
            patch.object(runtime_ac, "run_verification", return_value=_issue_1156_verification()),
            patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
        ):
            out = gate.recheck_merged(spec, checkout, merge_ci_green=True)
        assert out["result"] == "FAIL", (label, out)
        assert out["reason"] is None, (label, out)

    # Explicit exact-SHA passing node results override static workflow inference.
    exact_root = tmp_path / "exact_nodes"
    exact_root.mkdir()
    checkout, _head = _init_post_merge_fixture_repo(exact_root, monkeypatch)
    with (
        patch.object(runtime_ac, "run_verification", return_value=_issue_1156_verification()),
        patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
    ):
        missing_node = gate.recheck_merged(
            spec,
            checkout,
            merge_ci_green=True,
            ci_passed_nodes=[ISSUE_1156_FAILING_NODES[0]],
        )
        all_nodes = gate.recheck_merged(
            spec,
            checkout,
            merge_ci_green=True,
            ci_passed_nodes=ISSUE_1156_FAILING_NODES,
        )
    assert missing_node["result"] == "FAIL"
    assert all_nodes["result"] == "UNRUNNABLE"
    assert all_nodes["reason"] == "ci_disagrees"


def test_prior_ci_disagrees_does_not_suppress_first_delivery_fail(tmp_path, monkeypatch):
    checkout, sha = _init_post_merge_fixture_repo(tmp_path, monkeypatch, slow_marker=True)
    digest = gate._failing_nodes_digest(ISSUE_1156_FAILING_NODES)
    feedback.record_completion_event(
        "runtime-ac-post-merge:prior-ci-disagrees",
        event_type="verification",
        phase="post_merge_recheck",
        producer="runtime_ac_gate",
        event_id="event:post-merge-recheck:prior-ci-disagrees",
        status="completed",
        payload={
            "runtime_ac_post_merge": {
                "result": "UNRUNNABLE",
                "reason": "ci_disagrees",
                "issue": "stranske/Orchestrator#1156",
                "merge_sha": sha,
                "reopened": False,
                "commented": True,
                "delivery_complete": True,
                "failing_nodes": ISSUE_1156_FAILING_NODES,
                "failing_nodes_hash": digest,
                "transcript_path": str(tmp_path / "prior.txt"),
                "transcript_hash": "0" * 64,
            }
        },
    )
    spec = runtime_ac.author_issue_spec(
        "stranske/Orchestrator#1156",
        "## Acceptance Criteria\n- [ ] Named test `tests/test_coverage_round_1138.py` passes.\n",
        target="stranske/Orchestrator#1457",
    )
    with (
        patch.object(runtime_ac, "run_verification", return_value=_issue_1156_verification()),
        patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
    ):
        result = gate.recheck_merged(spec, checkout, merge_ci_green=True)
    assert result["result"] == "FAIL", result
    assert result["reason"] is None


def test_repeat_history_lookup_error_is_reported_not_treated_as_fail(tmp_path, monkeypatch):
    checkout, _sha = _init_post_merge_fixture_repo(tmp_path, monkeypatch, slow_marker=True)
    spec = runtime_ac.author_issue_spec(
        "stranske/Orchestrator#1156",
        "## Acceptance Criteria\n- [ ] Named test `tests/test_coverage_round_1138.py` passes.\n",
        target="stranske/Orchestrator#1457",
    )

    def broken_conn(*_args, **_kwargs):
        raise RuntimeError("database is locked")

    with patch.object(feedback, "_conn", side_effect=broken_conn):
        is_repeat, err = gate._is_repeat_failure(
            "stranske/Orchestrator#1156", ISSUE_1156_FAILING_NODES
        )
        assert is_repeat is False
        assert err is not None and "database is locked" in err

        with (
            patch.object(runtime_ac, "run_verification", return_value=_issue_1156_verification()),
            patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
        ):
            result = gate.recheck_merged(spec, checkout, merge_ci_green=True)
    assert result["result"] == "UNRUNNABLE", result
    assert result["reason"] == "tool_error", result
    assert result["detail"] == "repeat_history_lookup_failed", result
    assert "database is locked" in result["repeat_history_lookup_error"]
    assert "database is locked" in result["transcript"]


def test_mixed_environment_mismatch_and_ci_disagrees_keeps_transcript(tmp_path, monkeypatch):
    checkout, head = _init_post_merge_fixture_repo(tmp_path, monkeypatch)
    spec = runtime_ac.author_issue_spec(
        "stranske/Orchestrator#1156",
        "## Acceptance Criteria\n- [ ] Named test `tests/test_coverage_round_1138.py` passes.\n",
        target="stranske/Orchestrator#1457",
    )
    env_row = {
        "id": "AC0-ENV",
        "type": "command",
        "status": "FAIL",
        "returncode": 1,
        "stderr_tail": "1 failed\nsubprocess.CalledProcessError: Command ['/other/python3']",
    }
    ci_row = _issue_1156_verification()["check_results"][0]
    delivery_row = {
        "id": "AC9-REAL-FAIL",
        "type": "command",
        "status": "FAIL",
        "returncode": 1,
        "stdout_tail": "1 failed\nAssertionError: real delivery bug",
    }

    with patch.object(gate, "_worktree_interpreter", return_value=sys.executable):
        with patch.object(
            runtime_ac,
            "run_verification",
            return_value={"gate": {"verdict": "FAIL"}, "check_results": [env_row, ci_row]},
        ):
            mixed = gate.recheck_merged(spec, checkout, merge_ci_green=True)
        with patch.object(
            runtime_ac,
            "run_verification",
            return_value={"gate": {"verdict": "FAIL"}, "check_results": [env_row]},
        ):
            env_only = gate.recheck_merged(spec, checkout, merge_ci_green=True)
        with patch.object(
            runtime_ac,
            "run_verification",
            return_value={
                "gate": {"verdict": "FAIL"},
                "check_results": [env_row, ci_row, delivery_row],
            },
        ):
            with_delivery_fail = gate.recheck_merged(spec, checkout, merge_ci_green=True)

    assert mixed["result"] == "UNRUNNABLE" and mixed["reason"] == "ci_disagrees"
    assert mixed["failing_nodes"] == ISSUE_1156_FAILING_NODES
    assert env_only["result"] == "UNRUNNABLE" and env_only["reason"] == "environment_mismatch"
    assert with_delivery_fail["result"] == "FAIL"

    # End-to-end sweep: mixed env_mismatch + ci_disagrees posts the transcript without reopening.
    spec_dir = tmp_path / "specs"
    spec_dir.mkdir()
    gate.spec_path("stranske/Orchestrator#1457", spec_dir=spec_dir).write_text(
        json.dumps(spec), encoding="utf-8"
    )
    monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")
    monkeypatch.setenv("ORCH_RUNTIME_AC_REOPEN", "1")
    monkeypatch.setattr(backlog, "SUPPORTED_REPOS", ["stranske/Orchestrator"])
    monkeypatch.setattr(
        durability_sweep,
        "_merged_verifier_candidates",
        lambda: {("stranske/Orchestrator", 1457): {"fixture"}},
    )

    @contextmanager
    def provider(_target, _head):
        yield checkout

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", provider)
    calls, comments = [], []

    def gh(args):
        calls.append(args)
        if args[1:3] == ["api", "graphql"]:
            return {
                "data": {
                    "repository": {
                        "object": {"oid": head, "statusCheckRollup": {"state": "SUCCESS"}}
                    }
                }
            }, None
        if args[1:3] == ["pr", "view"]:
            return {
                "state": "MERGED",
                "mergeCommit": {"oid": head},
                "closingIssuesReferences": [{"number": 1156}],
            }, None
        if "--slurp" in args:
            return [comments], None
        if "POST" in args and args[4].endswith("/comments"):
            comments.append({"body": args[-1].removeprefix("body=")})
            return {}, None
        return {"state": "closed"}, None

    with (
        patch.object(
            runtime_ac,
            "run_verification",
            return_value={"gate": {"verdict": "FAIL"}, "check_results": [env_row, ci_row]},
        ),
        patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
    ):
        sweep_out = durability_sweep._post_merge_rechecks(
            dry_run=False, gh=gh, now=1795446025, spec_dir=spec_dir
        )
    assert sweep_out == {"rechecked": 1, "errors": []}
    assert len(comments) == 1
    assert comments[0]["body"].startswith(f"runtime-AC post-merge UNRUNNABLE on {head}")
    assert not any("PATCH" in call for call in calls)


def test_post_merge_receipt_omits_oversized_failing_nodes_and_rejects_unstored_write(
    tmp_path, monkeypatch
):
    checkout, head = _init_post_merge_fixture_repo(tmp_path, monkeypatch)
    spec = runtime_ac.author_issue_spec(
        "stranske/Orchestrator#1156",
        "## Acceptance Criteria\n- [ ] Named test `tests/test_coverage_round_1138.py` passes.\n",
        target="stranske/Orchestrator#1457",
    )
    spec_dir = tmp_path / "specs"
    spec_dir.mkdir()
    gate.spec_path("stranske/Orchestrator#1457", spec_dir=spec_dir).write_text(
        json.dumps(spec), encoding="utf-8"
    )
    monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")
    monkeypatch.setenv("ORCH_RUNTIME_AC_REOPEN", "1")
    monkeypatch.setattr(backlog, "SUPPORTED_REPOS", ["stranske/Orchestrator"])
    monkeypatch.setattr(
        durability_sweep,
        "_merged_verifier_candidates",
        lambda: {("stranske/Orchestrator", 1457): {"fixture"}},
    )

    @contextmanager
    def provider(_target, _head):
        yield checkout

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", provider)
    calls, comments = [], []

    def gh(args):
        calls.append(args)
        if args[1:3] == ["api", "graphql"]:
            return {
                "data": {
                    "repository": {
                        "object": {"oid": head, "statusCheckRollup": {"state": "SUCCESS"}}
                    }
                }
            }, None
        if args[1:3] == ["pr", "view"]:
            return {
                "state": "MERGED",
                "mergeCommit": {"oid": head},
                "closingIssuesReferences": [{"number": 1156}],
            }, None
        if "--slurp" in args:
            return [comments], None
        if "POST" in args and args[4].endswith("/comments"):
            comments.append({"body": args[-1].removeprefix("body=")})
            return {}, None
        return {"state": "closed"}, None

    # 32 node ids each <= 256 chars whose JSON escaping (\uXXXX / \\) exceeds 12 KB.
    oversized_nodes = [
        f"tests/test_unicode.py::test_case_{i:02d}[" + ("\\é" * 105) + "]"
        for i in range(feedback.MAX_COMPLETION_LIST_ITEMS)
    ]
    assert all(len(n) <= feedback.MAX_COMPLETION_STRING_CHARS for n in oversized_nodes)
    assert len(json.dumps(oversized_nodes).encode("utf-8")) > feedback.MAX_COMPLETION_EVENT_BYTES

    observation = {
        "result": "UNRUNNABLE",
        "reason": "ci_disagrees",
        "interpreter": sys.executable,
        "transcript": '{"check_results": []}',
        "failing_nodes": oversized_nodes,
    }
    with patch.object(gate, "recheck_merged", return_value=observation):
        sweep_out = durability_sweep._post_merge_rechecks(
            dry_run=False, gh=gh, now=1795446025, spec_dir=spec_dir
        )
    assert sweep_out == {"rechecked": 1, "errors": []}
    with feedback._conn() as conn:
        row = conn.execute(
            "SELECT validation_status, payload_json FROM completion_events "
            "WHERE producer='runtime_ac_gate' AND phase='post_merge_recheck'"
        ).fetchone()
    assert row is not None
    assert row[0] == "accepted"
    stored = json.loads(row[1])["runtime_ac_post_merge"]
    assert stored["delivery_complete"] is True
    assert stored["failing_nodes_hash"] == gate._failing_nodes_digest(oversized_nodes)
    assert "failing_nodes" not in stored

    # If record_completion_event rejects a write, the sweep must error out without commenting or
    # marking delivery complete.
    with feedback._conn() as conn:
        conn.execute("DELETE FROM completion_events")
    calls.clear()
    comments.clear()
    with (
        patch.object(gate, "recheck_merged", return_value=observation),
        patch.object(
            feedback,
            "record_completion_event",
            return_value={"validation_status": "rejected"},
        ),
    ):
        rejected_out = durability_sweep._post_merge_rechecks(
            dry_run=False, gh=gh, now=1795446025, spec_dir=spec_dir
        )
    assert rejected_out["rechecked"] == 0
    assert len(rejected_out["errors"]) == 1
    assert "was not stored" in rejected_out["errors"][0]
    assert comments == []
    assert not any("PATCH" in call for call in calls)


def test_workflow_detection_without_pyyaml_matches_ci_and_fails_closed(tmp_path, monkeypatch):
    # Gate/test-quality and stdlib-only runtimes do not install PyYAML.
    monkeypatch.setitem(sys.modules, "yaml", None)

    green_root = tmp_path / "green"
    green_root.mkdir()
    checkout, _head = _init_post_merge_fixture_repo(green_root, monkeypatch)
    spec = runtime_ac.author_issue_spec(
        "stranske/Orchestrator#1156",
        "## Acceptance Criteria\n- [ ] Named test `tests/test_coverage_round_1138.py` passes.\n",
        target="stranske/Orchestrator#1457",
    )
    with (
        patch.object(runtime_ac, "run_verification", return_value=_issue_1156_verification()),
        patch.object(gate, "_worktree_interpreter", return_value=sys.executable),
    ):
        result = gate.recheck_merged(spec, checkout, merge_ci_green=True)
    assert result["result"] == "UNRUNNABLE", result
    assert result["reason"] == "ci_disagrees", result

    # Reusable workflow caller with marker exclusion parses identically without PyYAML.
    reusable_wf = checkout / ".github" / "workflows" / "ci.yml"
    reusable_wf.write_text(
        "name: Gate\n"
        "on:\n"
        "  push:\n"
        "    branches: [main]\n"
        "jobs:\n"
        "  python-ci:\n"
        "    uses: stranske/Workflows/.github/workflows/reusable-10-ci-python.yml@main\n"
        "    with:\n"
        '      pytest_markers: "not quarantine and not slow"\n',
        encoding="utf-8",
    )
    excluded = gate._workflow_runs_test_target(
        checkout,
        "tests/test_coverage_round_1138.py",
        ISSUE_1156_FAILING_NODES[0],
        sharded_modules={"tests/test_coverage_round_1138.py"},
    )
    assert excluded == {"quarantine", "slow"}

    # Negative and unsupported-YAML cases still fail closed without PyYAML.
    fail_closed_cases = [
        (
            "path_filtered_same_indent_seq",
            "name: CI\non:\n  push:\n    paths:\n    - 'docs/**'\njobs:\n  test:\n    steps:\n      - run: pytest\n",
        ),
        (
            "comment_only_pytest",
            "name: Lint\non:\n  push:\njobs:\n  lint:\n    steps:\n      - run: |\n          # pytest tests/test_coverage_round_1138.py\n          echo done\n",
        ),
        (
            "continue_on_error_step",
            "name: CI\non: push\njobs:\n  test:\n    steps:\n      - continue-on-error: true\n        run: pytest\n",
        ),
        (
            "conditional_job",
            "name: CI\non: push\njobs:\n  test:\n    if: github.event_name == 'workflow_dispatch'\n    steps:\n      - run: pytest\n",
        ),
        (
            "yaml_anchor_fails_closed",
            "name: CI\non: push\nx-common: &base\n  run: pytest\njobs:\n  test:\n    steps:\n      - <<: *base\n",
        ),
    ]
    for label, text in fail_closed_cases:
        reusable_wf.write_text(text, encoding="utf-8")
        assert (
            gate._workflow_runs_test_target(
                checkout,
                "tests/test_coverage_round_1138.py",
                ISSUE_1156_FAILING_NODES[0],
                sharded_modules={"tests/test_coverage_round_1138.py"},
            )
            is None
        ), label

    # Real repository CI workflow parses and covers a sharded test module without PyYAML.
    repo_root = Path(__file__).resolve().parent.parent
    shards_path = repo_root / "config" / "test-shards.json"
    if shards_path.is_file() and (repo_root / ".github" / "workflows" / "ci.yml").is_file():
        shards = json.loads(shards_path.read_text(encoding="utf-8"))["shards"]
        sharded = {m for shard in shards for m in shard}
        assert (
            gate._workflow_runs_test_target(
                repo_root,
                "tests/test_runtime_ac_post_merge_break.py",
                "tests/test_runtime_ac_post_merge_break.py::test_ci_green_merge_assertion_fail_is_ci_disagrees_not_reopened",
                sharded_modules=sharded,
            )
            == set()
        )
