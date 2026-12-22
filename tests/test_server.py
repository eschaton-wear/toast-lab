import csv
import http.client
import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

import server


SECRET = "dummy-private-fixture-secret"
MODES = ["external", "pglz", "lz4", *(f"zstd-{n}" for n in range(1, 23))]


class FakeEngine:
    def __init__(self):
        self.probe_release = threading.Event()
        self.probe_release.set()
        self.started = threading.Event()
        self.release = threading.Event()
        self.probe_state = "ready"
        self.lz4_status = "available"
        self.calls = []
        self.failure = False

    def probe(self, dsn):
        self.probe_release.wait(2)
        return {"ready": self.probe_state == "ready", "connection_state": self.probe_state,
                "pg_version": "18.4 (fixture)" if self.probe_state == "ready" else None,
                "block_size": 8192, "lz4": self.lz4_status == "available", "lz4_status": self.lz4_status,
                "zstd_levels": list(range(1, 23)), "message": f"private {dsn} {SECRET}"}

    def run_experiment(self, params, dsn, progress):
        self.calls.append(params)
        progress(1, 2, "external", "insert", "Вставка " + SECRET)
        self.started.set()
        if not self.release.wait(3) or self.failure:
            raise RuntimeError(f"database exception {dsn}")
        progress(2, 2, "", "done", "Готово")
        return {
            "rows": [
                {"id": mode, "strategy": "EXTERNAL", "status": "ok",
                 "reason": "=not-a-formula" if i == 0 else None,
                 "saving_pct": -1.5, "physical_saving_pct": -2, "frame_ratio": 1.23,
                 "operations": {"index": {"db_ms": 1, "decode_ms": .1, "restore_ms": .2, "total_ms": 1.4}},
                 "plans": {"index": {"nodes": []}}, "verification": {"actual_methods": {"none": 100}}}
                for i, mode in enumerate(MODES)
            ],
            "params": params, "logical_bytes": params["rows"] * params["value_bytes"],
            "environment": {"timing_scope": "TEMP. Время клиента.", "password": SECRET},
            "raw": {mode: [{"repeat": 1, "operations": {"index": {"total_ms": 1.2}}}] for mode in MODES},
            "nested": {"dsn": dsn},
        }


class Params(unittest.TestCase):
    def test_huge_presets_and_boundary(self):
        self.assertEqual(server.params_from_json({"rows": 100000, "value_bytes": 1024})["rows"], 100000)
        self.assertEqual(server.params_from_json({"rows": 2048, "value_bytes": 65536})["rows"], 2048)
        self.assertEqual(server.params_from_json({})["repeats"], 10)

    def test_invalid_fractions_unknowns_and_volume(self):
        for bad in (None, [], {"rows": True}, {"rows": 99}, {"rows": 100001}, {"value_bytes": 127},
                    {"value_bytes": 1024.0}, {"value_bytes": 65537}, {"data_type": "jsonb"},
                    {"data_type": ["TEXT"]}, {"repeat_pct": -1}, {"repeat_pct": 101},
                    {"repeats": 0}, {"repeats": 11}, {"seed": 2**32}, {"PGPASSWORD": "test"},
                    {"rows": 2049, "value_bytes": 65536}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                server.params_from_json(bad)


class HTTPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        assets = Path(tmp.name)
        for file in ("index.html", "style.css", "app.js"):
            (assets / file).write_text(file, encoding="utf-8")
        (assets / "secret.txt").write_text(SECRET, encoding="utf-8")
        self.engine = FakeEngine()
        self.db = server.Connection(self.engine, f"password={SECRET}", (SECRET,), console=True,
                                    classifier=lambda _: "offline")
        self.server = server.LocalServer(self.engine, 0, assets, self.db)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": .025}, daemon=True)
        self.thread.start()
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.engine.release.set()
        self.engine.probe_release.set()
        self.db.stop()
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.server.server_close()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(server.HOST, self.server.server_port, timeout=2)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            result = response.read()
            self.assertNotIn(SECRET.encode(), result)
            return response.status, dict(response.getheaders()), result
        finally:
            conn.close()

    def post(self, value=None, *, body=None, headers=None):
        if body is None:
            body = json.dumps({} if value is None else value)
        return self.request("POST", "/api/run", body,
                            {"Origin": self.server.origin, "Content-Type": "application/json", **(headers or {})})

    def wait(self, path, predicate):
        limit = time.monotonic() + 2.5
        while time.monotonic() < limit:
            code, _, body = self.request("GET", path)
            self.assertEqual(code, 200)
            result = json.loads(body)
            if predicate(result):
                return result
            time.sleep(.025)
        self.fail("HTTP state did not change")

    def ready(self):
        self.db.start()
        return self.wait("/api/health", lambda d: d["state"] == "ready")

    def test_route_allowlist_and_headers(self):
        for route, typ in (("/", "text/html"), ("/index.html", "text/html"),
                           ("/style.css", "text/css"), ("/app.js", "text/javascript")):
            code, headers, _ = self.request("GET", route)
            self.assertEqual(code, 200)
            self.assertIn(typ, headers["Content-Type"])
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
            self.assertNotIn("Access-Control-Allow-Origin", headers)
        for route in ("/server.py", "/postgres.example.env", "/secret.txt", "/..%2fsecret.txt",
                      "/api/health?password=not-accepted", "/api/run"):
            self.assertEqual(self.request("GET", route)[0], 404)

    def test_host_origin_and_anti_cors(self):
        for headers in ({"Host": "invalid.example"}, {"Origin": "https://invalid.example"},
                        {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}):
            self.assertEqual(self.post(headers=headers)[0], 403)
        self.assertEqual(self.request("POST", "/api/run", "{}",
                                      {"Content-Type": "application/json"})[0], 403)
        self.assertEqual(self.request("GET", "/api/health?retry=1",
                                      headers={"Origin": "https://invalid.example"})[0], 403)
        self.assertEqual(self.request("OPTIONS", "/api/run")[0], 501)
        self.assertFalse(self.engine.calls)

    def test_invalid_json_and_request_size(self):
        for body in (b"\xff", "{", '{"rows":NaN}', '{"seed":1,"seed":2}', '{"repeats":true}', '{"secret":1}'):
            self.assertEqual(self.post(body=body)[0], 400)
        self.assertEqual(self.post(body=" " * 4097)[0], 413)
        self.assertEqual(self.post(headers={"Content-Type": "text/plain"})[0], 415)
        self.assertFalse(self.engine.calls)

    def test_probe_offline_is_nonblocking_and_retry_recovers(self):
        self.engine.probe_state = "offline"
        self.engine.probe_release.clear()
        self.db.start()
        self.assertEqual(json.loads(self.request("GET", "/api/health")[2])["state"], "checking")
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.post()[0], 503)
        self.engine.probe_release.set()
        offline = self.wait("/api/health", lambda d: d["state"] == "offline")
        self.assertFalse(offline["ready"])
        self.assertFalse(self.db.prompt.is_set())
        self.engine.probe_state = "ready"
        self.assertEqual(self.request("GET", "/api/health?retry=1")[0], 200)
        result = self.wait("/api/health", lambda d: d["state"] == "ready")
        self.assertEqual(result["pg_version"], "18.4")
        self.assertEqual(result["block_size"], 8192)
        self.assertEqual(result["zstd_levels"], list(range(1, 23)))
        self.assertEqual(result["lz4_status"], "available")

    def test_lz4_unsupported_and_unverified_stay_different(self):
        self.engine.lz4_status = "unsupported"
        result = self.ready()
        self.assertIn("не поддерживает", result["message"])
        self.engine.lz4_status = "unverified"
        self.request("GET", "/api/health?retry=1")
        result = self.wait("/api/health", lambda d: d["lz4_status"] == "unverified" and d["ready"])
        self.assertIn("не удалось подтвердить", result["message"])
        self.assertNotIn("не поддерживает", result["message"])

    def test_prompt_status_does_not_block_loopback(self):
        self.engine.probe_state = "authentication"
        self.db.start()
        self.wait("/api/health", lambda d: d["state"] == "authentication")
        self.assertTrue(self.db.prompt.wait(1))
        self.assertTrue(self.db.begin_prompt())
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.post()[0], 503)

    def test_finish_job_csv_scope_and_no_history(self):
        self.ready()
        code, _, raw = self.post({"rows": 100, "data_type": "JSONB", "repeats": 1})
        self.assertEqual(code, 202)
        ident = json.loads(raw)["id"]
        path = "/api/run/" + ident
        self.assertTrue(self.engine.started.wait(1))
        state = self.wait(path, lambda d: d["done"] == 1)
        self.assertEqual((state["mode"], state["operation"], state["state"]), ("external", "insert", "running"))
        self.assertEqual(self.post()[0], 409)
        self.assertEqual(self.request("GET", path + "/csv")[0], 409)
        self.engine.release.set()
        state = self.wait(path, lambda d: d["state"] == "done")
        self.assertEqual(len(state["result"]["rows"]), 25)
        self.assertEqual(state["result"]["nested"], {})
        self.assertEqual(state["result"]["environment"], {"timing_scope": "TEMP. Время клиента."})
        code, headers, data = self.request("GET", path + "/csv")
        self.assertEqual(code, 200)
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        exported = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig")), delimiter=";"))
        self.assertEqual([x["id"] for x in exported], MODES)
        first = exported[0]
        self.assertEqual(first["reason"], "'=not-a-formula")
        self.assertEqual(first["saving_pct"], "-1.5")
        self.assertEqual(first["index_restore_ms"], "0.2")
        self.assertEqual(first["frame_ratio"], "1.23")
        self.assertEqual(first["physical_saving_pct"], "-2")
        self.assertIn("TEMP", first["timing_scope"])
        self.assertTrue(json.loads(first["raw_repeats_json"]))
        self.assertEqual(self.post()[0], 202)
        self.assertEqual(self.request("GET", path)[0], 404)
        self.assertEqual(self.request("GET", path + "/csv")[0], 404)

    def test_failed_job_does_not_expose_driver_text(self):
        self.ready()
        self.engine.failure = True
        self.engine.release.set()
        path = "/api/run/" + json.loads(self.post()[2])["id"]
        state = self.wait(path, lambda d: d["state"] == "error")
        self.assertNotIn("database exception", state["error"])
        self.assertEqual(self.request("GET", path + "/csv")[0], 409)


class Configuration(unittest.TestCase):
    def setUp(self):
        try:
            from psycopg.conninfo import conninfo_to_dict
        except ImportError:
            self.skipTest("Test needs installed psycopg")
        self.parse = conninfo_to_dict

    def test_local_env_and_no_dns(self):
        dsn, secrets = server.local_connection({"PGHOST": "localhost", "PGPORT": "5433",
                    "PGUSER": "toast", "PGDATABASE": "lab", "PGPASSWORD": SECRET})
        values = self.parse(dsn)
        self.assertEqual((values["host"],values["hostaddr"],values["port"]), ("localhost","127.0.0.1","5433"))
        self.assertEqual(values["gssencmode"], "disable")
        self.assertEqual(values["dbname"], "lab")
        self.assertIn(SECRET, secrets)

    def test_no_remote_or_authority_override(self):
        for env in ({"PGHOST": "machine.example"}, {"PGHOSTADDR": "198.51.100.26"},
                    {"PGHOST": "127.0.0.1,127.0.0.2"}, {"PGSERVICE": "alias"},
                    {"PGPORT": "99999"}, {"TOAST_LAB_DSN": "malformed-secret=" + SECRET}):
            with self.subTest(env=env), self.assertRaises(ValueError) as exc:
                server.local_connection(env)
            self.assertNotIn(SECRET, str(exc.exception))


if __name__ == "__main__":
    unittest.main()
