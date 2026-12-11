"""Hosted exploration recovery evidence (#1451) uses retained sqlite counts and binomial rule."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import hosted_exploration_evidence as evidence
import route_weights_export as export


class HostedExplorationEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.db_path = self.root / "feedback.db"
        self.receipt = {
            "branch": export.EXPORT_BRANCH,
            "challenger_filter": export.CHALLENGER_FILTER,
            "published_commit": "b" * 40,
            "generated_at": "2026-11-05T10:00:00Z",
            "deployed_at": "2026-11-05T11:00:00Z",
            "deployed_epoch": evidence.ISSUE_1451_DEPLOYED_EPOCH,
            "deployment_evidence": (
                f"stranske/Orchestrator/actions/runs/{evidence.ISSUE_1451_PUSH_AUDIT}"
                "/successful-push"
            ),
        }
        export.write_document(self.state / export.CHALLENGER_DEPLOY_FILE, self.receipt)

    def _seed_issue_scenario(self):
        epoch = evidence.ISSUE_1451_DEPLOYED_EPOCH
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                "CREATE TABLE agent_switches (source TEXT, delegation_source TEXT, "
                "switched_ts INTEGER)"
            )
            for _ in range(2):
                connection.execute(
                    "INSERT INTO agent_switches VALUES ('policy', 'route_weights_exploration', ?)",
                    (epoch - 10,),
                )
            for _ in range(52):
                connection.execute(
                    "INSERT INTO agent_switches VALUES ('policy', 'route_weights', ?)",
                    (epoch - 20,),
                )
            for _ in range(4):
                connection.execute(
                    "INSERT INTO agent_switches VALUES ('policy', 'route_weights_exploration', ?)",
                    (epoch + 10,),
                )
            for _ in range(5):
                connection.execute(
                    "INSERT INTO agent_switches VALUES ('policy', 'route_weights', ?)",
                    (epoch + 20,),
                )

    def test_collect_embeds_deployment_provenance_and_passes_binomial_rule(self):
        self._seed_issue_scenario()
        observation = evidence.collect_observation(
            self.db_path, self.state, executed_at="2026-12-11T05:00:00Z"
        )
        self.assertEqual(
            observation["queries"]["exploration_post_deploy"]["sql"],
            evidence.EXPLORATION_COUNT_SQL,
        )
        self.assertEqual(
            observation["deployment_provenance"]["push_audit"], evidence.ISSUE_1451_PUSH_AUDIT
        )
        self.assertTrue(observation["decision"]["pass"])
        self.assertLess(observation["decision"]["p_value"], evidence.ALPHA)

    def test_write_retains_exact_query_and_execution_timestamp(self):
        self._seed_issue_scenario()
        observation = evidence.collect_observation(
            self.db_path, self.state, executed_at="2026-12-11T05:00:00Z"
        )
        path = evidence.write_observation(self.state, observation)
        retained = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(retained["executed_at"], "2026-12-11T05:00:00Z")
        self.assertEqual(
            retained["queries"]["exploration_post_deploy"]["parameter"],
            evidence.ISSUE_1451_DEPLOYED_EPOCH,
        )

    def test_refuses_without_verified_push_audit(self):
        self._seed_issue_scenario()
        bad = dict(self.receipt, deployment_evidence="audit-without-run-id")
        export.write_document(self.state / export.CHALLENGER_DEPLOY_FILE, bad)
        with self.assertRaises(ValueError):
            evidence.collect_observation(self.db_path, self.state)

    def test_one_sided_tail_matches_issue_1451_fixture(self):
        p_value = evidence.one_sided_binomial_upper_tail(successes=4, trials=9, null_rate=2 / 54)
        self.assertAlmostEqual(p_value, 0.00020406706622840492, places=12)

    def test_decision_requires_four_qualifying_exploration_switches(self):
        self._seed_issue_scenario()
        epoch = evidence.ISSUE_1451_DEPLOYED_EPOCH
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                "DELETE FROM agent_switches WHERE delegation_source='route_weights_exploration' "
                "AND switched_ts > ?",
                (epoch,),
            )
            for offset in (10, 20):
                connection.execute(
                    "INSERT INTO agent_switches VALUES ('policy', 'route_weights_exploration', ?)",
                    (epoch + offset,),
                )
        observation = evidence.collect_observation(
            self.db_path, self.state, executed_at="2026-12-11T05:00:00Z"
        )
        self.assertEqual(observation["verification"]["result"], 2)
        self.assertFalse(observation["decision"]["pass"])

    def test_recheck_uses_retained_literal_sql(self):
        self._seed_issue_scenario()
        count = evidence.recheck_exploration_count(self.db_path)
        self.assertEqual(count, 4)
        literal = evidence.exploration_verification_sql_literal()
        self.assertIn("1794325381", literal)
        self.assertEqual(
            evidence.exploration_verification_sqlite_command(self.db_path),
            f'sqlite3 -readonly {self.db_path} "{literal}"',
        )

    def test_recheck_retention_ties_query_to_push_audit(self):
        self._seed_issue_scenario()
        retention = evidence.collect_recheck_retention(
            self.db_path, self.state, executed_at="2026-12-11T06:00:00Z"
        )
        self.assertEqual(retention["schema"], evidence.RECHECK_SCHEMA)
        self.assertEqual(retention["executed_at"], "2026-12-11T06:00:00Z")
        self.assertEqual(retention["verification"]["result"], 4)
        self.assertEqual(
            retention["deployment_provenance"]["push_audit"], evidence.ISSUE_1451_PUSH_AUDIT
        )
        self.assertIn(
            evidence.ISSUE_1451_PUSH_AUDIT,
            retention["deployment_provenance"]["deployment_evidence"],
        )
        path = evidence.write_observation(self.state, retention)
        retained = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(
            retained["verification"]["sql"], evidence.exploration_verification_sql_literal()
        )


if __name__ == "__main__":
    unittest.main()
