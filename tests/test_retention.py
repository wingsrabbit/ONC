import os
import sys
import tempfile
import unittest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

import db  # noqa: E402
import api  # noqa: E402

from flask import Flask  # noqa: E402


DAY_MS = 86400 * 1000


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_path = db.DB_PATH
        self.old_retain_days = db.RETAIN_DAYS
        db.DB_PATH = os.path.join(self.tmp.name, "nc.sqlite")
        db.RETAIN_DAYS = db.DEFAULT_RETAIN_DAYS
        db.init_db()
        self.old_admin_token = api.ADMIN_TOKEN
        api.ADMIN_TOKEN = "retention-test-admin"
        app = Flask(__name__)
        app.register_blueprint(api.api_bp, url_prefix="/api")
        self.client = app.test_client()

    def tearDown(self):
        db.DB_PATH = self.old_db_path
        db.RETAIN_DAYS = self.old_retain_days
        api.ADMIN_TOKEN = self.old_admin_token
        self.tmp.cleanup()

    def _insert_history(self, age_days, suffix):
        ts = db.now_ms() - age_days * DAY_MS
        with db.get_conn() as c:
            c.execute(
                "INSERT INTO results (task_id, ts, latency, packet_loss, jitter, success) "
                "VALUES (?,?,?,?,?,?)",
                ("task-retention", ts, float(age_days), 0.0, 0.1, 1),
            )
            c.execute(
                "INSERT INTO resources (node_id, ts, cpu, mem, disk) VALUES (?,?,?,?,?)",
                ("node-" + suffix, ts, 1.0, 2.0, 3.0),
            )

    def _counts(self):
        with db.get_conn() as c:
            results = c.execute("SELECT COUNT(*) n FROM results").fetchone()["n"]
            resources = c.execute("SELECT COUNT(*) n FROM resources").fetchone()["n"]
        return results, resources

    def test_fresh_database_defaults_to_30_days(self):
        self.assertEqual(db.DEFAULT_RETAIN_DAYS, 30)
        self.assertEqual(db.get_settings()["data_retention_days"], 30)
        self.assertEqual(db.get_retention_days(), 30)
        with db.get_conn() as c:
            indexes = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            results_plan = " ".join(
                r["detail"] for r in c.execute("EXPLAIN QUERY PLAN DELETE FROM results WHERE ts < 0")
            )
            resources_plan = " ".join(
                r["detail"] for r in c.execute("EXPLAIN QUERY PLAN DELETE FROM resources WHERE ts < 0")
            )
        self.assertIn("idx_results_ts", indexes)
        self.assertIn("idx_resources_ts", indexes)
        self.assertIn("idx_results_ts", results_plan)
        self.assertIn("idx_resources_ts", resources_plan)

    def test_default_prune_keeps_29_days_and_deletes_31_days(self):
        self._insert_history(29, "keep")
        self._insert_history(31, "delete")

        self.assertTrue(db.maybe_prune(min_interval_sec=0))
        self.assertEqual(self._counts(), (1, 1))

        history = db.get_task_history_bucketed("task-retention", "30d")
        self.assertEqual(history["buckets_with_data"], 1)
        self.assertEqual(history["history"][0]["latency"], 29.0)

    def test_persisted_setting_overrides_default_and_resets_throttle(self):
        with db.get_conn() as c:
            c.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('last_prune', '123')")

        settings = db.update_settings({"data_retention_days": 60})
        self.assertEqual(settings["data_retention_days"], 60)
        self.assertEqual(db.get_retention_days(), 60)

        with db.get_conn() as c:
            last_prune = c.execute("SELECT value FROM meta WHERE key='last_prune'").fetchone()["value"]
        self.assertEqual(last_prune, "0")

        self._insert_history(31, "keep-at-60")
        db.prune_old()
        self.assertEqual(self._counts(), (1, 1))

    def test_existing_explicit_three_day_setting_is_preserved(self):
        db.update_settings({"data_retention_days": 3})
        self.assertEqual(db.get_retention_days(), 3)

    def test_invalid_retention_values_are_rejected_without_partial_write(self):
        invalid = (0, -1, 366, None, True, 30.5, "30")
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    db.update_settings({"site_title": "must-not-write", "data_retention_days": value})
                self.assertNotEqual(db.get_settings()["site_title"], "must-not-write")

    def test_corrupt_persisted_value_falls_back_safely(self):
        with db.get_conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('set_data_retention_days', ?)",
                ('"not-a-number"',),
            )
        self.assertEqual(db.get_retention_days(), 30)

    def test_settings_api_rejects_non_object_and_invalid_retention(self):
        headers = {"X-Admin-Token": "retention-test-admin"}
        bad_requests = (
            {"data": "not-json", "content_type": "text/plain"},
            {"data": "null", "content_type": "application/json"},
            {"data": "[30]", "content_type": "application/json"},
            {"data": '{"data_retention_days": 0}', "content_type": "application/json"},
            {"data": '{"data_retention_days": "30"}', "content_type": "application/json"},
        )
        for kwargs in bad_requests:
            with self.subTest(kwargs=kwargs):
                response = self.client.put("/api/settings", headers=headers, **kwargs)
                self.assertEqual(response.status_code, 400)

        response = self.client.put(
            "/api/settings", headers=headers, json={"data_retention_days": 30}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["settings"]["data_retention_days"], 30)


if __name__ == "__main__":
    unittest.main()
