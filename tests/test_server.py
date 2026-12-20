from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import urlopen

from project_pulse.server import make_server

from tests.helpers import git_available, init_repo


@unittest.skipUnless(git_available(), "Git is required for server integration tests")
class ServerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        repo = init_repo(self.root / "demo")
        (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
        self.server = make_server(self.root, port=0, max_depth=2)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host, self.port = self.server.server_address[:2]
        self.base = f"http://{self.host}:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp.cleanup()

    def get(self, path: str):
        return urlopen(f"{self.base}{path}", timeout=5)  # noqa: S310 - local test server

    def test_health_scan_static_asset_and_report_routes(self) -> None:
        with self.get("/api/health") as response:
            health = json.load(response)
            self.assertTrue(health["ok"])
            self.assertTrue(health["read_only"])
            self.assertEqual(response.headers["X-Frame-Options"], "DENY")

        with self.get("/api/scan?refresh=1") as response:
            scan = json.load(response)
            self.assertEqual(scan["summary"]["total_projects"], 1)
            self.assertEqual(scan["repositories"][0]["name"], "demo")
            self.assertEqual(response.headers["Cache-Control"], "no-store")

        with self.get("/") as response:
            html = response.read().decode("utf-8")
            self.assertIn("Project Pulse", html)
            self.assertIn("/assets/app.js", html)

        with self.get("/api/report.md") as response:
            report = response.read().decode("utf-8")
            self.assertIn("# Project Pulse workspace report", report)
            self.assertIn("attachment", response.headers["Content-Disposition"])

    def test_encoded_path_traversal_is_rejected(self) -> None:
        connection = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            connection.request("GET", "/%2e%2e/pyproject.toml")
            response = connection.getresponse()
            response.read()
            self.assertEqual(response.status, 404)
        finally:
            connection.close()

    def test_server_rejects_mutating_http_methods(self) -> None:
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            with self.subTest(method=method):
                connection = http.client.HTTPConnection(self.host, self.port, timeout=5)
                try:
                    connection.request(method, "/api/scan", body=b"{}")
                    response = connection.getresponse()
                    payload = json.loads(response.read().decode("utf-8"))
                    self.assertEqual(response.status, 405)
                    self.assertIn("read-only", payload["error"])
                finally:
                    connection.close()

    def test_server_rejects_dns_rebinding_host_and_cross_origin_reads(self) -> None:
        connection = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            connection.request("GET", "/api/health", headers={"Host": "attacker.example"})
            response = connection.getresponse()
            response.read()
            self.assertEqual(response.status, 421)
        finally:
            connection.close()

        connection = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            connection.request(
                "GET",
                "/api/health",
                headers={"Origin": "https://attacker.example"},
            )
            response = connection.getresponse()
            response.read()
            self.assertEqual(response.status, 403)
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
