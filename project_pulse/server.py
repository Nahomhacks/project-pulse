"""Loopback-only HTTP server for the Project Pulse dashboard."""

from __future__ import annotations

import json
import mimetypes
import os
import socket
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import parse_qs, unquote, urlparse, urlsplit

from . import __version__
from .reports import build_json_report, build_markdown_report
from .scanner import scan_workspace


STATIC_ROOT = (Path(__file__).resolve().parent / "web").resolve()
LOOPBACK_REQUEST_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_LOOPBACK_BIND_ALIASES = {
    "127.0.0.1": "127.0.0.1",
    "::1": "::1",
    "[::1]": "::1",
    # Canonicalize instead of asking the operating system to resolve the
    # hostname. Project Pulse never needs DNS in order to start its server.
    "localhost": "127.0.0.1",
}


def _normalize_loopback_host(host: str) -> str:
    """Return a literal loopback bind address or reject the request."""

    normalized = str(host).strip().casefold()
    try:
        return _LOOPBACK_BIND_ALIASES[normalized]
    except KeyError as exc:
        raise ValueError(
            "Dashboard binding is loopback-only: --host must be 127.0.0.1, "
            "::1, or localhost. Wildcard, LAN, and other hostname binds are disabled."
        ) from exc


class ScanService:
    """Thread-safe short-lived scan cache shared by HTTP requests."""

    def __init__(self, root: Path, *, max_depth: int, max_repos: int, ttl_seconds: float = 2.0):
        self.root = root.expanduser().resolve()
        self.max_depth = max_depth
        self.max_repos = max_repos
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._value: dict | None = None
        self._created_at = 0.0

    def get(self, *, force: bool = False) -> dict:
        with self._lock:
            fresh = self._value is not None and time.monotonic() - self._created_at < self.ttl_seconds
            if force or not fresh:
                self._value = scan_workspace(
                    self.root,
                    max_depth=self.max_depth,
                    max_repos=self.max_repos,
                )
                self._created_at = time.monotonic()
            return self._value


class PulseHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows SO_REUSEADDR permits multiple listeners on the same port, which
    # can send requests to stale scanner processes. POSIX reuse keeps restarts
    # practical without that behavior.
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        """Bind without HTTPServer's reverse-DNS lookup for ``server_name``."""

        TCPServer.server_bind(self)
        self.server_name = str(self.server_address[0])
        self.server_port = int(self.server_address[1])

    def __init__(
        self,
        server_address,
        handler_class,
        *,
        service: ScanService,
        verbose: bool,
        allowed_hosts: set[str],
    ):
        self.address_family = socket.AF_INET6 if server_address[0] == "::1" else socket.AF_INET
        super().__init__(server_address, handler_class)
        self.service = service
        self.verbose = verbose
        self.allowed_hosts = {host.casefold() for host in allowed_hosts}


class PulseRequestHandler(BaseHTTPRequestHandler):
    server: PulseHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        if self.server.verbose:
            super().log_message(fmt, *args)

    def _security_headers(self, *, api: bool = False) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
            "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        )
        self.send_header("Cache-Control", "no-store" if api else "no-cache")

    def _send_bytes(
        self,
        payload: bytes,
        *,
        content_type: str,
        status: HTTPStatus = HTTPStatus.OK,
        api: bool = False,
        disposition: str | None = None,
        extra_headers: dict[str, str] | None = None,
        include_body: bool = True,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        if disposition:
            self.send_header("Content-Disposition", disposition)
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self._security_headers(api=api)
        self.end_headers()
        if include_body:
            self.wfile.write(payload)

    def _json_error(
        self,
        status: HTTPStatus,
        message: str,
        *,
        extra_headers: dict[str, str] | None = None,
        include_body: bool = True,
    ) -> None:
        payload = json.dumps({"error": message, "status": int(status)}).encode("utf-8")
        self._send_bytes(
            payload,
            content_type="application/json; charset=utf-8",
            status=status,
            api=True,
            extra_headers=extra_headers,
            include_body=include_body,
        )

    @staticmethod
    def _host_source(value: str) -> tuple[str | None, int | None]:
        """Parse an HTTP Host header and return its effective host and port."""

        try:
            parsed = urlsplit(f"//{value}")
            if (
                parsed.username
                or parsed.password
                or parsed.path
                or parsed.query
                or parsed.fragment
            ):
                return None, None
            hostname = parsed.hostname.casefold() if parsed.hostname else None
            return hostname, parsed.port if parsed.port is not None else 80
        except ValueError:
            return None, None

    @staticmethod
    def _origin_source(value: str) -> tuple[str | None, int | None]:
        """Parse a serialized HTTP origin and return its effective host and port."""

        try:
            parsed = urlsplit(value)
            if (
                parsed.scheme.casefold() != "http"
                or not parsed.netloc
                or parsed.username
                or parsed.password
                or parsed.path
                or parsed.query
                or parsed.fragment
            ):
                return None, None
            hostname = parsed.hostname.casefold() if parsed.hostname else None
            return hostname, parsed.port if parsed.port is not None else 80
        except ValueError:
            return None, None

    def _validate_request_source(self) -> tuple[HTTPStatus, str] | None:
        host_header = self.headers.get("Host", "")
        hostname, port = self._host_source(host_header)
        server_port = int(self.server.server_address[1])
        if hostname not in self.server.allowed_hosts or port != server_port:
            return HTTPStatus.MISDIRECTED_REQUEST, "Unrecognized local host."

        origin = self.headers.get("Origin")
        if origin:
            origin_host, origin_port = self._origin_source(origin)
            if origin_host not in self.server.allowed_hosts or origin_port != server_port:
                return HTTPStatus.FORBIDDEN, "Cross-origin workspace reads are not allowed."
        return None

    def _route_api(self, path: str, query: dict[str, list[str]], *, include_body: bool) -> bool:
        if path == "/api/health":
            payload = json.dumps(
                {
                    "ok": True,
                    "version": __version__,
                    "root": str(self.server.service.root),
                    "read_only": True,
                }
            ).encode("utf-8")
            self._send_bytes(
                payload,
                content_type="application/json; charset=utf-8",
                api=True,
                include_body=include_body,
            )
            return True
        if path not in {"/api/scan", "/api/report.json", "/api/report.md"}:
            return False
        try:
            force = query.get("refresh", ["0"])[0] == "1"
            scan = self.server.service.get(force=force)
        except Exception as exc:
            self._json_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                f"The workspace scan failed: {exc}",
                include_body=include_body,
            )
            return True
        if path == "/api/scan":
            payload = json.dumps(scan, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._send_bytes(
                payload,
                content_type="application/json; charset=utf-8",
                api=True,
                include_body=include_body,
            )
        elif path == "/api/report.json":
            payload = build_json_report(scan).encode("utf-8")
            self._send_bytes(
                payload,
                content_type="application/json; charset=utf-8",
                api=True,
                disposition='attachment; filename="project-pulse-snapshot.json"',
                include_body=include_body,
            )
        else:
            payload = build_markdown_report(scan).encode("utf-8")
            self._send_bytes(
                payload,
                content_type="text/markdown; charset=utf-8",
                api=True,
                disposition='attachment; filename="project-pulse-report.md"',
                include_body=include_body,
            )
        return True

    def _serve_static(self, path: str, *, include_body: bool) -> None:
        relative = "index.html" if path in {"", "/"} else unquote(path).lstrip("/")
        try:
            target = (STATIC_ROOT / relative).resolve()
            target.relative_to(STATIC_ROOT)
        except (ValueError, OSError):
            self._json_error(HTTPStatus.NOT_FOUND, "Not found", include_body=include_body)
            return
        if not target.is_file():
            self._json_error(HTTPStatus.NOT_FOUND, "Not found", include_body=include_body)
            return
        try:
            payload = target.read_bytes()
        except OSError:
            self._json_error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "The dashboard asset could not be read.",
                include_body=include_body,
            )
            return
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in {"application/javascript", "application/json"}:
            content_type += "; charset=utf-8"
        self._send_bytes(payload, content_type=content_type, include_body=include_body)

    def _dispatch(self, *, include_body: bool = True) -> None:
        source_error = self._validate_request_source()
        if source_error:
            status, message = source_error
            self._json_error(status, message, include_body=include_body)
            return
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query, keep_blank_values=False)
        if parsed.path.startswith("/api/"):
            if not self._route_api(parsed.path, query, include_body=include_body):
                self._json_error(HTTPStatus.NOT_FOUND, "Unknown API route", include_body=include_body)
            return
        self._serve_static(parsed.path, include_body=include_body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        self._dispatch(include_body=True)

    def do_HEAD(self) -> None:  # noqa: N802 - stdlib handler API
        self._dispatch(include_body=False)

    def _drain_small_request_body(self, limit: int = 4096) -> None:
        """Read a small unread body before closing so Windows does not send TCP RST."""

        raw_length = self.headers.get("Content-Length")
        if not raw_length:
            return
        try:
            length = int(raw_length)
        except ValueError:
            return
        if 0 < length <= limit:
            try:
                # A client may promise a body and never send it.
                self.connection.settimeout(1)
                self.rfile.read(length)
            except OSError:
                return

    def _reject_method(self) -> None:
        self._drain_small_request_body()
        self.close_connection = True
        self._json_error(
            HTTPStatus.METHOD_NOT_ALLOWED,
            "This read-only server accepts GET and HEAD requests only.",
            extra_headers={"Allow": "GET, HEAD", "Connection": "close"},
        )

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        self._reject_method()

    def do_PUT(self) -> None:  # noqa: N802 - stdlib handler API
        self._reject_method()

    def do_PATCH(self) -> None:  # noqa: N802 - stdlib handler API
        self._reject_method()

    def do_DELETE(self) -> None:  # noqa: N802 - stdlib handler API
        self._reject_method()

    def do_OPTIONS(self) -> None:  # noqa: N802 - stdlib handler API
        self._reject_method()


def make_server(
    root: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    max_depth: int = 3,
    max_repos: int = 80,
    verbose: bool = False,
) -> PulseHTTPServer:
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Scan root does not exist or is not a directory: {root}")
    bind_host = _normalize_loopback_host(host)
    service = ScanService(root, max_depth=max_depth, max_repos=max_repos)
    return PulseHTTPServer(
        (bind_host, port),
        PulseRequestHandler,
        service=service,
        verbose=verbose,
        allowed_hosts=set(LOOPBACK_REQUEST_HOSTS),
    )
