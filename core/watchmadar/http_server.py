"""The local HTTP server: the web UI's static files plus a small JSON API.

=========================  ==================================================
``GET /``                  the dashboard (``web/index.html`` and its assets)
``GET /api/metrics``       current payload (``?force=1`` probes right away)
``GET /health``            liveness check
``GET/POST /api/settings`` read / save the collector settings
``POST /api/test-connection``  try unsaved SSH settings once
``POST /api/storage/project-dirs``  add / remove user-configured ``/dpc/...`` scan directories
``POST /api/storage/scan-project``  trigger on-demand ``du`` scan of configured ``/dpc/...`` directories
=========================  ==================================================

It binds 127.0.0.1 by default. POST bodies must be ``application/json``: a
page on another origin cannot send that without a CORS preflight, which this
server never approves, so other websites cannot change the settings.

A website can also point its own domain name at 127.0.0.1 (DNS rebinding); to
the browser it then is this server's origin. Such a request still carries that
name in its ``Host`` header, so while the server only listens on this computer
it answers only to IP addresses, localhost and the computer's own name. Whoever
opens it to the network with ``--host`` may reach it by any name.
"""

from __future__ import annotations

import gzip
import hashlib
import ipaddress
import json
import os
import socket
import socketserver
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import APP_VERSION, paths, platforms
from .collector import (
    add_project_scan_dir,
    get_events_since,
    get_insights,
    get_offline_snapshot,
    inspect_user_job,
    is_desktop_shell_active,
    latest_event_seq,
    load_job_history,
    load_metrics_response,
    note_desktop_client_poll,
    remove_project_scan_dir,
    send_test_notification,
    trigger_project_du_scan,
    update_settings,
)

RELEASES_URL = "https://github.com/Yiozolm/WatchMadar/releases"
RELEASES_API_URL = "https://api.github.com/repos/Yiozolm/WatchMadar/releases/latest"
from .settings import get_settings
from .ssh import test_connection

# How many ports above the requested one to try before giving up.
PORT_PROBE_LIMIT = 50

_DISCONNECT_ERRORS = (BrokenPipeError, ConnectionAbortedError, ConnectionResetError)
_STATIC_ASSETS: dict[str, dict] = {}
_STATIC_LOCK = threading.Lock()
_STATIC_SPEC = (
    ("/index.html", "index.html", "text/html; charset=utf-8", True),
    ("/styles.css", "styles.css", "text/css; charset=utf-8", True),
    ("/app.js", "app.js", "application/javascript; charset=utf-8", True),
    ("/logo.png", "logo.png", "image/png", False),
)


def _get_static_asset(url_path: str) -> dict | None:
    target = "/index.html" if url_path == "/" else ("/logo.png" if url_path == "/favicon.ico" else url_path)
    asset = _STATIC_ASSETS.get(target)
    if asset is not None:
        return asset
    with _STATIC_LOCK:
        if target in _STATIC_ASSETS:
            return _STATIC_ASSETS[target]
        for route, filename, content_type, compressible in _STATIC_SPEC:
            if route == target:
                file_path = paths.web_root() / filename
                if not file_path.is_file():
                    return None
                raw = file_path.read_bytes()
                etag = f'"{hashlib.sha256(raw).hexdigest()[:16]}"'
                gz = gzip.compress(raw, compresslevel=6) if compressible else b""
                entry = {
                    "raw": raw,
                    "gzip": gz,
                    "etag": etag,
                    "content_type": content_type,
                    "compressible": compressible,
                }
                _STATIC_ASSETS[route] = entry
                return entry
    return None


def warm_static_assets() -> None:
    for route, _, _, _ in _STATIC_SPEC:
        _get_static_asset(route)


def _host_name(host_header: str) -> str:
    """The name or address in a ``Host`` header, without the port."""
    host = host_header.strip().lower()
    if host.startswith("["):  # [::1]:8766
        return host[1:].partition("]")[0]
    return host.partition(":")[0].rstrip(".")


def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class DashboardHandler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(paths.web_root()), **kwargs)

    def parse_request(self) -> bool:
        """Refuse a request for a foreign host name before any method handles it."""
        if not super().parse_request():
            return False
        if self._host_allowed():
            return True
        self._refuse(
            403,
            "Unknown host name",
            "Open the dashboard as http://127.0.0.1 or http://localhost.",
        )
        return False

    def _refuse(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Answer with an error without using the request body.

        A small body is read and dropped afterwards: closing the connection while
        the client still sends resets it, and on Windows the client may then
        never see the answer.
        """
        self.send_error(code, message, explain)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if 0 < length <= 65536:
                self.connection.settimeout(1.0)
                self.rfile.read(length)
        except (ValueError, OSError):
            pass

    def _host_allowed(self) -> bool:
        header = self.headers.get("Host")
        if header is None or not self.server.local_only:  # browsers always send the header
            return True
        host = _host_name(header)
        return host in self.server.host_names or _is_ip_address(host)

    def _accepts_gzip(self) -> bool:
        return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

    def _write_bytes(
        self,
        payload: bytes,
        content_type: str,
        cache_control: str | None = None,
        etag: str | None = None,
        is_gzip: bool = False,
        vary_encoding: bool = False,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        try:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            if cache_control:
                self.send_header("Cache-Control", cache_control)
            if etag:
                self.send_header("ETag", etag)
            if vary_encoding:
                self.send_header("Vary", "Accept-Encoding")
            if is_gzip:
                self.send_header("Content-Encoding", "gzip")
            if extra_headers:
                for key, val in extra_headers.items():
                    self.send_header(key, val)
            self.send_header("Content-Length", str(len(payload)))
            super().end_headers()
            self.wfile.write(payload)
        except _DISCONNECT_ERRORS:
            return

    def _write_not_modified(self, etag: str) -> None:
        try:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", "0")
            super().end_headers()
        except _DISCONNECT_ERRORS:
            return

    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def do_GET(self):  # noqa: N802 - stdlib API name
        parsed = urlparse(self.path)
        path = parsed.path
        accept_gzip = self._accepts_gzip()

        if path == "/api/metrics":
            if self.headers.get("X-WatchMadar-Client") == "desktop":
                note_desktop_client_poll()
            query = parse_qs(parsed.query)
            force = query.get("force", ["0"])[0] == "1"
            _, data, is_gz = load_metrics_response(force=force, accept_gzip=accept_gzip)
            self._write_bytes(
                data,
                "application/json; charset=utf-8",
                cache_control="no-store",
                is_gzip=is_gz,
                vary_encoding=True,
                extra_headers={
                    "X-Refresh-Ms": str(get_settings()["refresh_ms"]),
                    "X-Desktop-Shell": "1" if is_desktop_shell_active() else "0",
                    "X-Latest-Event-Seq": str(latest_event_seq()),
                },
            )
            return

        if path == "/api/settings":
            raw = json.dumps(get_settings(), ensure_ascii=False).encode("utf-8")
            data = gzip.compress(raw, compresslevel=5) if accept_gzip and len(raw) > 256 else raw
            is_gz = data is not raw
            self._write_bytes(
                data,
                "application/json; charset=utf-8",
                cache_control="no-store",
                is_gzip=is_gz,
                vary_encoding=True,
            )
            return

        if path == "/api/jobs/history":
            query = parse_qs(parsed.query)
            try:
                days = int(query.get("days", ["7"])[0])
            except (TypeError, ValueError):
                days = 7
            force = query.get("force", ["0"])[0] == "1"
            result = load_job_history(days=days, force=force)
            raw = json.dumps(result, ensure_ascii=False).encode("utf-8")
            data = gzip.compress(raw, compresslevel=5) if accept_gzip and len(raw) > 256 else raw
            self._write_bytes(
                data,
                "application/json; charset=utf-8",
                cache_control="no-store",
                is_gzip=data is not raw,
                vary_encoding=True,
            )
            return

        if path == "/api/jobs/inspect":
            query = parse_qs(parsed.query)
            job_id = query.get("id", [""])[0]
            try:
                lines = int(query.get("lines", ["250"])[0])
            except (TypeError, ValueError):
                lines = 250
            result = inspect_user_job(job_id=job_id, max_lines=lines)
            raw = json.dumps(result, ensure_ascii=False).encode("utf-8")
            data = gzip.compress(raw, compresslevel=5) if accept_gzip and len(raw) > 256 else raw
            self._write_bytes(
                data,
                "application/json; charset=utf-8",
                cache_control="no-store",
                is_gzip=data is not raw,
                vary_encoding=True,
            )
            return

        if path == "/health":
            self._write_bytes(b'{"status":"ok"}', "application/json")
            return

        if path == "/api/version":
            raw = json.dumps(
                {
                    "version": APP_VERSION,
                    "releases_url": RELEASES_URL,
                    "releases_api": RELEASES_API_URL,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            self._write_bytes(raw, "application/json; charset=utf-8", cache_control="no-store")
            return

        if path == "/api/events":
            query = parse_qs(parsed.query)
            try:
                since = max(0, int(query.get("since", ["0"])[0]))
            except (TypeError, ValueError):
                since = 0
            raw = json.dumps(get_events_since(since), ensure_ascii=False).encode("utf-8")
            data = gzip.compress(raw, compresslevel=5) if accept_gzip and len(raw) > 256 else raw
            self._write_bytes(
                data,
                "application/json; charset=utf-8",
                cache_control="no-store",
                is_gzip=data is not raw,
                vary_encoding=True,
            )
            return

        if path == "/api/insights":
            query = parse_qs(parsed.query)
            try:
                days = int(query.get("days", ["30"])[0])
            except (TypeError, ValueError):
                days = 30
            tz_offset_min: int | None = None
            raw_tz = query.get("tz_offset", [""])[0].strip()
            if raw_tz:
                try:
                    tz_offset_min = int(raw_tz)
                except (TypeError, ValueError):
                    tz_offset_min = None
            raw = json.dumps(get_insights(days=days, tz_offset_min=tz_offset_min), ensure_ascii=False).encode("utf-8")
            data = gzip.compress(raw, compresslevel=5) if accept_gzip and len(raw) > 256 else raw
            self._write_bytes(
                data,
                "application/json; charset=utf-8",
                cache_control="no-store",
                is_gzip=data is not raw,
                vary_encoding=True,
            )
            return

        if path == "/api/snapshot":
            raw = json.dumps(get_offline_snapshot(), ensure_ascii=False).encode("utf-8")
            data = gzip.compress(raw, compresslevel=5) if accept_gzip and len(raw) > 256 else raw
            self._write_bytes(
                data,
                "application/json; charset=utf-8",
                cache_control="no-store",
                is_gzip=data is not raw,
                vary_encoding=True,
            )
            return

        asset = _get_static_asset(path)
        if asset is not None:
            if self.headers.get("If-None-Match") == asset["etag"]:
                self._write_not_modified(asset["etag"])
                return
            use_gz = accept_gzip and asset["compressible"] and bool(asset["gzip"])
            data = asset["gzip"] if use_gz else asset["raw"]
            self._write_bytes(
                data,
                asset["content_type"],
                cache_control="no-cache",
                etag=asset["etag"],
                is_gzip=use_gz,
                vary_encoding=asset["compressible"],
            )
            return

        try:
            super().do_GET()
        except _DISCONNECT_ERRORS:
            return

    def _read_json_body(self) -> dict | None:
        """Return the JSON object in the request body, or ``None`` after
        answering with an error.

        Only ``application/json`` is accepted: a page on another origin cannot
        send that content type without a CORS preflight, which this server
        never approves, so other sites cannot change the SSH settings.
        """
        if self.headers.get_content_type() != "application/json":
            self._refuse(415, "Content-Type must be application/json")
            return None
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        except ValueError:
            body = None
        if not isinstance(body, dict):
            self.send_error(400, "Request body must be a JSON object")
            return None
        return body

    def do_POST(self):  # noqa: N802 - stdlib API name
        path = urlparse(self.path).path
        accept_gzip = self._accepts_gzip()
        if path == "/api/settings":
            body = self._read_json_body()
            if body is None:
                return
            updated = update_settings(body)
            raw = json.dumps(updated, ensure_ascii=False).encode("utf-8")
            data = gzip.compress(raw, compresslevel=5) if accept_gzip and len(raw) > 256 else raw
            self._write_bytes(
                data,
                "application/json; charset=utf-8",
                cache_control="no-store",
                is_gzip=data is not raw,
                vary_encoding=True,
            )
            return
        if path == "/api/test-connection":
            body = self._read_json_body()
            if body is None:
                return
            raw = json.dumps(test_connection(body), ensure_ascii=False).encode("utf-8")
            data = gzip.compress(raw, compresslevel=5) if accept_gzip and len(raw) > 256 else raw
            self._write_bytes(
                data,
                "application/json; charset=utf-8",
                cache_control="no-store",
                is_gzip=data is not raw,
                vary_encoding=True,
            )
            return
        if path == "/api/storage/project-dirs":
            body = self._read_json_body()
            if body is None:
                return
            action = body.get("action")
            target_path = body.get("path")
            if action == "add" and isinstance(target_path, str):
                result = add_project_scan_dir(target_path)
            elif action == "remove" and isinstance(target_path, str):
                result = remove_project_scan_dir(target_path)
            else:
                result = {"ok": False, "error": "action must be 'add' or 'remove' with a string path"}
            raw = json.dumps(result, ensure_ascii=False).encode("utf-8")
            data = gzip.compress(raw, compresslevel=5) if accept_gzip and len(raw) > 256 else raw
            self._write_bytes(
                data,
                "application/json; charset=utf-8",
                cache_control="no-store",
                is_gzip=data is not raw,
                vary_encoding=True,
            )
            return
        if path == "/api/storage/scan-project":
            body = self._read_json_body()
            if body is None:
                return
            target = body.get("path", "all")
            if target is None:
                target = "all"
            if not isinstance(target, str):
                result = {"ok": False, "error": "path must be a string"}
            else:
                result = trigger_project_du_scan(target)
            raw = json.dumps(result, ensure_ascii=False).encode("utf-8")
            data = gzip.compress(raw, compresslevel=5) if accept_gzip and len(raw) > 256 else raw
            self._write_bytes(
                data,
                "application/json; charset=utf-8",
                cache_control="no-store",
                is_gzip=data is not raw,
                vary_encoding=True,
            )
            return
        if path == "/api/events/test":
            body = self._read_json_body()
            if body is None:
                return
            lang = str(body.get("lang") or "zh")
            raw = json.dumps(send_test_notification(lang=lang), ensure_ascii=False).encode("utf-8")
            self._write_bytes(raw, "application/json; charset=utf-8", cache_control="no-store")
            return
        if path == "/api/open-release":
            body = self._read_json_body()
            if body is None:
                return
            url = str(body.get("url") or RELEASES_URL).strip()
            if not url.startswith(RELEASES_URL):
                url = RELEASES_URL
            try:
                platforms.current().open_url(url)
                result = {"ok": True, "url": url}
            except OSError as exc:
                result = {"ok": False, "error": str(exc)}
            raw = json.dumps(result, ensure_ascii=False).encode("utf-8")
            self._write_bytes(raw, "application/json; charset=utf-8", cache_control="no-store")
            return
        self._refuse(404)

    def handle(self):
        try:
            super().handle()
        except _DISCONNECT_ERRORS:
            return

    def finish(self):
        try:
            super().finish()
        except _DISCONNECT_ERRORS:
            return

    def log_message(self, fmt, *args):
        if os.environ.get("MADAR_DASHBOARD_QUIET") == "1" or sys.stderr is None:
            return
        super().log_message(fmt, *args)


class DashboardServer(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets two processes bind the same port, which
    # would make the free-port probe succeed on a port that is already taken.
    allow_reuse_address = os.name != "nt"
    daemon_threads = True

    def server_bind(self):
        given_host = str(self.server_address[0]).lower()
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # Bind like TCPServer, but skip HTTPServer's socket.getfqdn(host): that
        # reverse DNS lookup can stall start-up for ~30 s on some Macs (seen on
        # GitHub's macOS runners). server_name is only used by CGI, not here.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port
        # For the check of the Host header; see the module docstring.
        self.local_only = ipaddress.ip_address(host).is_loopback
        self.host_names = {"localhost", given_host, socket.gethostname().lower()}


def bind_free_port(host: str, start: int, attempts: int = PORT_PROBE_LIMIT) -> DashboardServer:
    """Bind the first free port at or above ``start``."""
    last_error: OSError | None = None
    for port in range(start, min(start + attempts, 65536)):
        try:
            return DashboardServer((host, port), DashboardHandler)
        except OSError as exc:
            last_error = exc
    raise SystemExit(
        f"No free port in {start}-{min(start + attempts, 65536) - 1} on {host}: {last_error}"
    )
