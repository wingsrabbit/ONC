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


FIXED_NOW = 1_800_000_000_000  # 恰好落在 15 分钟桶边界
MINUTE_MS = 60 * 1000


class NodeHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_path = db.DB_PATH
        self.old_now_ms = db.now_ms
        db.DB_PATH = os.path.join(self.tmp.name, "nc.sqlite")
        db.now_ms = lambda: FIXED_NOW
        db.init_db()

        app = Flask(__name__)
        app.register_blueprint(api.api_bp, url_prefix="/api")
        self.client = app.test_client()

        with db.get_conn() as c:
            rows = [
                # 两个不同的 15 分钟桶；后两行应聚合为一个均值点。
                ("node-1", FIXED_NOW - 20 * MINUTE_MS, 10, 20, 30, 1, 1, 2, 1),
                ("node-1", FIXED_NOW - 10 * MINUTE_MS, 30, 40, 50, 3, 2, 4, 1),
                ("node-1", FIXED_NOW - 5 * MINUTE_MS, 50, 60, 70, 5, 4, 8, 1),
                # 低流量单独一个桶，聚合后不应被 3 位小数截成 0。
                ("node-1", FIXED_NOW - 40 * MINUTE_MS, 5, 5, 5, 0.5, 0.000123, 0.000456, 1),
                # 窗口外数据不得出现在 24h 历史中。
                ("node-1", FIXED_NOW - 25 * 60 * MINUTE_MS, 99, 99, 99, 9, 9, 9, 1),
                # 另一节点不得串入。
                ("node-2", FIXED_NOW - 5 * MINUTE_MS, 88, 88, 88, 8, 8, 8, 1),
            ]
            c.executemany(
                "INSERT INTO resources "
                "(node_id, ts, cpu, mem, disk, load, net_in, net_out, uptime_days) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                rows,
            )

    def tearDown(self):
        db.DB_PATH = self.old_db_path
        db.now_ms = self.old_now_ms
        self.tmp.cleanup()

    def test_24h_history_is_15_minute_bucketed(self):
        data = db.get_node_history_bucketed("node-1", "24h")
        self.assertEqual(data["bucket_seconds"], 900)
        self.assertEqual(data["buckets_total"], 96)
        self.assertEqual(data["buckets_with_data"], 3)
        self.assertEqual(data["unit"], "15分钟")

        low, first, second = data["history"]
        self.assertLess(low["ts"], first["ts"])
        self.assertLess(first["ts"], second["ts"])
        self.assertEqual(low["net_in"], 0.000123)
        self.assertEqual(low["net_out"], 0.000456)
        self.assertEqual(first["samples"], 1)
        self.assertEqual(first["cpu"], 10.0)
        self.assertEqual(second["samples"], 2)
        self.assertEqual(second["cpu"], 40.0)
        self.assertEqual(second["mem"], 50.0)
        self.assertEqual(second["disk"], 60.0)
        self.assertEqual(second["load"], 4.0)
        self.assertEqual(second["net_in"], 3.0)
        self.assertEqual(second["net_out"], 6.0)

    def test_range_api_and_legacy_minutes_api(self):
        response = self.client.get("/api/public/node/node-1/history?range=24h")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["buckets_total"], 96)

        response = self.client.get("/api/public/node/node-1/history?range=7d")
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.get_json())

        response = self.client.get("/api/public/node/node-1/history?minutes=30")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.get_json()["history"]), 3)

    def test_bucket_query_uses_node_timestamp_index(self):
        bucket_ms = 15 * MINUTE_MS
        cutoff = FIXED_NOW - 24 * 60 * MINUTE_MS
        with db.get_conn() as c:
            plan = " ".join(
                row["detail"] for row in c.execute(
                    "EXPLAIN QUERY PLAN SELECT (ts/?)*? AS b, AVG(cpu) "
                    "FROM resources WHERE node_id=? AND ts>=? GROUP BY b ORDER BY b",
                    (bucket_ms, bucket_ms, "node-1", cutoff),
                )
            )
        self.assertIn("idx_resources_node_ts", plan)


if __name__ == "__main__":
    unittest.main()
