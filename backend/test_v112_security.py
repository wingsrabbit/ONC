import importlib
import os
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import netacl
import webserver


def reload_backend_modules(data_dir):
    os.environ["DATA_DIR"] = data_dir
    for name in ("app", "api", "db"):
        sys.modules.pop(name, None)
    db = importlib.import_module("db")
    app = importlib.import_module("app")
    return db, app


class AgentAllowlistTests(unittest.TestCase):
    def test_cidr_validation_normalizes_single_ips_and_rejects_bad_values(self):
        got = netacl.normalize_agent_allowed_cidrs("31.77.185.2, 2001:db8::1\n31.77.185.0/24")
        self.assertEqual(got.splitlines(), ["31.77.185.2/32", "2001:db8::1/128", "31.77.185.0/24"])
        with self.assertRaisesRegex(ValueError, "格式错误"):
            netacl.normalize_agent_allowed_cidrs("31.77.185.2,not-an-ip")

    def test_create_node_requires_agent_allowed_cidrs(self):
        with tempfile.TemporaryDirectory() as td:
            db, appmod = reload_backend_modules(td)
            db.create_user("admin", "strong-password", role="admin", created_by="test")
            sys.modules["api"].webserver.apply_settings = lambda settings, agent_allowed_cidrs=None: (True, "ok")
            client = appmod.app.test_client()
            token = client.post("/api/auth/login", json={
                "username": "admin",
                "password": "strong-password",
            }).get_json()["token"]
            resp = client.post("/api/nodes", json={"name": "node-a"}, headers={"Authorization": "Bearer " + token})
            self.assertEqual(resp.status_code, 400)
            self.assertIn("允许上报来源", resp.get_json()["error"])

    def test_agent_auth_still_401_and_public_ip_uses_forwarded_for(self):
        with tempfile.TemporaryDirectory() as td:
            db, appmod = reload_backend_modules(td)
            node = db.create_node("node-a", agent_allowed_cidrs="31.77.185.2")
            client = appmod.app.test_client()
            bad = client.post("/api/agent/report", headers={"Authorization": "Bearer bad"}, json={})
            self.assertEqual(bad.status_code, 401)

            ok = client.post(
                "/api/agent/report",
                headers={
                    "Authorization": "Bearer " + node["token"],
                    "X-Forwarded-For": "31.77.185.2, 127.0.0.1",
                },
                json={"resources": {}, "results": [], "agent_version": "1.12"},
            )
            self.assertEqual(ok.status_code, 200)
            saved = db.get_node(node["id"])
            self.assertEqual(saved["public_ip"], "31.77.185.2")

    def test_node_token_is_bound_to_that_nodes_allowed_source(self):
        with tempfile.TemporaryDirectory() as td:
            db, appmod = reload_backend_modules(td)
            a = db.create_node("node-a", agent_allowed_cidrs="31.77.185.2")
            b = db.create_node("node-b", agent_allowed_cidrs="31.77.185.3")
            client = appmod.app.test_client()

            crossed = client.post(
                "/api/agent/report",
                headers={
                    "Authorization": "Bearer " + b["token"],
                    "X-Forwarded-For": "31.77.185.2",
                },
                json={"resources": {}, "results": []},
            )
            self.assertEqual(crossed.status_code, 403)

            ok = client.post(
                "/api/agent/report",
                headers={
                    "Authorization": "Bearer " + b["token"],
                    "X-Forwarded-For": "31.77.185.3",
                },
                json={"resources": {}, "results": []},
            )
            self.assertEqual(ok.status_code, 200)
            self.assertIsNotNone(a["token"])

    def test_disabled_node_token_is_rejected_and_excluded_from_caddy_allowlist(self):
        with tempfile.TemporaryDirectory() as td:
            db, appmod = reload_backend_modules(td)
            node = db.create_node("node-a", agent_allowed_cidrs="31.77.185.2")
            db.update_node(node["id"], enabled=0)
            self.assertEqual(db.list_agent_allowed_cidrs(), [])

            client = appmod.app.test_client()
            resp = client.post(
                "/api/agent/report",
                headers={
                    "Authorization": "Bearer " + node["token"],
                    "X-Forwarded-For": "31.77.185.2",
                },
                json={"resources": {}, "results": []},
            )
            self.assertEqual(resp.status_code, 403)
            self.assertIn("disabled", resp.get_json()["error"])

    def test_disabling_node_reloads_caddy_without_that_nodes_cidr(self):
        with tempfile.TemporaryDirectory() as td:
            db, appmod = reload_backend_modules(td)
            db.create_user("admin", "strong-password", role="admin", created_by="test")
            a = db.create_node("node-a", agent_allowed_cidrs="31.77.185.2")
            db.create_node("node-b", agent_allowed_cidrs="31.77.185.3")
            seen = []
            sys.modules["api"].webserver.apply_settings = (
                lambda settings, agent_allowed_cidrs=None: (seen.append(agent_allowed_cidrs) or (True, "ok"))
            )

            client = appmod.app.test_client()
            token = client.post("/api/auth/login", json={
                "username": "admin",
                "password": "strong-password",
            }).get_json()["token"]
            resp = client.patch(
                "/api/nodes/" + a["id"],
                json={"enabled": 0},
                headers={"Authorization": "Bearer " + token},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(seen[-1], ["31.77.185.3/32"])

    def test_legacy_public_ip_migrates_to_agent_allowed_cidrs(self):
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(td, exist_ok=True)
            con = sqlite3.connect(os.path.join(td, "nc.sqlite"))
            con.execute(
                "CREATE TABLE nodes ("
                "id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL UNIQUE, "
                "label_1 TEXT DEFAULT '', label_2 TEXT DEFAULT '', label_3 TEXT DEFAULT '', "
                "enabled INTEGER DEFAULT 1, public_hidden INTEGER DEFAULT 0, pending_update INTEGER DEFAULT 0, "
                "status TEXT DEFAULT 'offline', last_seen INTEGER, agent_version TEXT, public_ip TEXT, private_ip TEXT, "
                "cpu REAL, mem REAL, disk REAL, load REAL, net_in REAL, net_out REAL, uptime_days REAL, created_at TEXT NOT NULL)"
            )
            con.execute(
                "INSERT INTO nodes (id, name, token_hash, public_ip, created_at) VALUES (?,?,?,?,?)",
                ("n-old", "old", "hash", "31.77.185.2", "2026-07-02 00:00:00"),
            )
            con.commit()
            con.close()
            db, _ = reload_backend_modules(td)
            db.init_db()
            node = db.get_node("n-old")
            self.assertEqual(node["agent_allowed_cidrs"], "31.77.185.2/32")

    def test_caddyfile_generates_8080_remote_ip_allowlist(self):
        txt = webserver.generate_caddyfile({"web_mode": "http", "web_http_port": 80}, [
            "31.77.185.2/32",
            "2001:db8::1/128",
        ])
        self.assertIn(":8080 {", txt)
        self.assertIn("@agent_allowed remote_ip 31.77.185.2/32 2001:db8::1/128", txt)
        self.assertIn("handle @agent_allowed", txt)
        self.assertIn("reverse_proxy 127.0.0.1:18080", txt)
        self.assertIn("respond 403", txt)

    def test_caddyfile_defaults_8080_to_403_without_any_allowlist(self):
        txt = webserver.generate_caddyfile({"web_mode": "http", "web_http_port": 80}, [])
        agent_block = txt.split(":8080 {", 1)[1]
        self.assertIn("respond 403", agent_block)
        self.assertNotIn("reverse_proxy", agent_block)

    def test_web_entry_remains_unrestricted_by_agent_allowlist(self):
        txt = webserver.generate_caddyfile({"web_mode": "http", "web_http_port": 80}, ["31.77.185.2/32"])
        web_block = txt.split(":80 {", 1)[1].split(":8080 {", 1)[0]
        self.assertIn("reverse_proxy 127.0.0.1:18080", web_block)
        self.assertNotIn("remote_ip", web_block)


if __name__ == "__main__":
    unittest.main()
