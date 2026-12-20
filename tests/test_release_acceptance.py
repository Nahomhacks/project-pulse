from __future__ import annotations

import http.client
import io
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr
from pathlib import Path
from unittest.mock import patch

from project_pulse.cli import main
from project_pulse.server import ScanService, _normalize_loopback_host, make_server

from tests.helpers import git_available, init_repo


@contextmanager
def running_server(root: Path):
    server = make_server(root, port=0, max_depth=2)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def request(server, method: str, path: str, *, headers: dict[str, str] | None = None):
    host, port = server.server_address[:2]
    connection = http.client.HTTPConnection(host, port, timeout=10)
    try:
        connection.request(method, path, body=b"{}" if method != "GET" else None, headers=headers or {})
        response = connection.getresponse()
        payload = response.read()
        return response.status, response.headers, payload
    finally:
        connection.close()


class LocalityAcceptanceTests(unittest.TestCase):
    def test_bind_host_normalization_accepts_only_explicit_loopback_values(self) -> None:
        self.assertEqual(_normalize_loopback_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(_normalize_loopback_host("localhost"), "127.0.0.1")
        self.assertEqual(_normalize_loopback_host("LOCALHOST"), "127.0.0.1")
        self.assertEqual(_normalize_loopback_host("::1"), "::1")
        self.assertEqual(_normalize_loopback_host("[::1]"), "::1")

        for host in ("", "0.0.0.0", "::", "192.168.1.10", "127.0.0.2", "example.com"):
            with self.subTest(host=host), self.assertRaisesRegex(ValueError, "loopback-only"):
                _normalize_loopback_host(host)

    def test_localhost_bind_is_canonicalized_without_hostname_or_dns_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch("project_pulse.server.socket.getfqdn", side_effect=AssertionError("DNS lookup")),
                patch("project_pulse.server.socket.gethostbyname_ex", side_effect=AssertionError("DNS lookup")),
                patch("project_pulse.server.socket.getaddrinfo", side_effect=AssertionError("DNS lookup")),
            ):
                server = make_server(Path(directory), host="localhost", port=0)
            try:
                self.assertEqual(server.server_address[0], "127.0.0.1")
                self.assertEqual(server.allowed_hosts, {"127.0.0.1", "::1", "localhost"})
            finally:
                server.server_close()

    def test_cli_rejects_wildcard_bind_with_clear_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                exit_code = main(
                    ["serve", "--root", directory, "--host", "0.0.0.0", "--port", "0"]
                )

        self.assertEqual(exit_code, 2)
        self.assertIn("loopback-only", stderr.getvalue())
        self.assertIn("Wildcard, LAN", stderr.getvalue())


@unittest.skipUnless(git_available(), "Git is required for release acceptance tests")
class ReleaseAPIIntegrationTests(unittest.TestCase):
    def test_empty_root_api_and_restrictive_response_surface(self) -> None:
        with tempfile.TemporaryDirectory() as directory, running_server(Path(directory)) as server:
            status, headers, body = request(server, "GET", "/api/scan?refresh=1")
            scan = json.loads(body.decode("utf-8"))

            self.assertEqual(status, 200)
            self.assertEqual(scan["summary"]["total_projects"], 0)
            self.assertEqual(scan["summary"]["analyzed_projects"], 0)
            self.assertEqual(scan["repositories"], [])
            self.assertEqual(scan["errors"], [])
            self.assertIn("No Git projects found", scan["headline"])
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["X-Frame-Options"], "DENY")
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])

            for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
                with self.subTest(method=method):
                    method_status, method_headers, method_body = request(
                        server, method, "/api/scan"
                    )
                    payload = json.loads(method_body.decode("utf-8"))
                    self.assertEqual(method_status, 405)
                    self.assertEqual(method_headers["Cache-Control"], "no-store")
                    self.assertIn("read-only", payload["error"])

    def test_request_source_rejects_non_loopback_host_and_origin(self) -> None:
        with tempfile.TemporaryDirectory() as directory, running_server(Path(directory)) as server:
            port = server.server_address[1]
            status, _, _ = request(
                server,
                "GET",
                "/api/health",
                headers={"Host": "192.168.1.10"},
            )
            self.assertEqual(status, 421)

            status, _, _ = request(
                server,
                "GET",
                "/api/health",
                headers={"Origin": "http://192.168.1.10"},
            )
            self.assertEqual(status, 403)

            for origin in (
                "http://localhost",
                f"https://127.0.0.1:{port}",
                f"http://user@localhost:{port}",
            ):
                with self.subTest(origin=origin):
                    status, _, _ = request(
                        server,
                        "GET",
                        "/api/health",
                        headers={"Origin": origin},
                    )
                    self.assertEqual(status, 403)

            status, _, _ = request(
                server,
                "GET",
                "/api/health",
                headers={"Host": "localhost"},
            )
            self.assertEqual(status, 421)

            status, _, _ = request(
                server,
                "GET",
                "/api/health",
                headers={"Origin": f"http://localhost:{port}"},
            )
            self.assertEqual(status, 200)

    def test_forced_rescan_observes_filesystem_mutation_and_new_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = init_repo(root / "freshness")
            (repo / "first.txt").write_text("first\n", encoding="utf-8")

            with running_server(root) as server:
                first_status, _, first_body = request(server, "GET", "/api/scan?refresh=1")
                first = json.loads(first_body.decode("utf-8"))
                (repo / "second.txt").write_text("second\n", encoding="utf-8")
                second_status, _, second_body = request(server, "GET", "/api/scan?refresh=1")
                second = json.loads(second_body.decode("utf-8"))

            self.assertEqual(first_status, 200)
            self.assertEqual(second_status, 200)
            self.assertEqual(first["summary"]["visible_changes"], 1)
            self.assertEqual(second["summary"]["visible_changes"], 2)
            self.assertNotEqual(first["scanned_at"], second["scanned_at"])
            self.assertEqual(second["repositories"][0]["status"]["total"], 2)

    def test_concurrent_forced_rescans_are_serialized_and_never_reuse_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            service = ScanService(Path(directory), max_depth=1, max_repos=5)
            state_lock = threading.Lock()
            start = threading.Event()
            state = {"active": 0, "max_active": 0, "calls": 0}

            def fake_scan(root: Path, *, max_depth: int, max_repos: int) -> dict:
                del root, max_depth, max_repos
                with state_lock:
                    state["active"] += 1
                    state["calls"] += 1
                    sequence = state["calls"]
                    state["max_active"] = max(state["max_active"], state["active"])
                try:
                    time.sleep(0.02)
                    return {"sequence": sequence}
                finally:
                    with state_lock:
                        state["active"] -= 1

            def force_scan(_: int) -> dict:
                start.wait(timeout=2)
                return service.get(force=True)

            with patch("project_pulse.server.scan_workspace", side_effect=fake_scan):
                with ThreadPoolExecutor(max_workers=4) as executor:
                    futures = [executor.submit(force_scan, index) for index in range(4)]
                    start.set()
                    results = [future.result(timeout=3) for future in futures]

            self.assertEqual(state["calls"], 4)
            self.assertEqual(state["max_active"], 1)
            self.assertEqual({result["sequence"] for result in results}, {1, 2, 3, 4})


if __name__ == "__main__":
    unittest.main()
