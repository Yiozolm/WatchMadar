"""Settings, per-platform paths, the single-instance guard and the sidecar protocol."""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))

from watchmadar import paths, platforms, settings  # noqa: E402
from watchmadar.platforms.base import PosixInstanceGuard  # noqa: E402
from watchmadar.platforms.linux import LinuxPlatform  # noqa: E402
from watchmadar.platforms.macos import MacPlatform  # noqa: E402
from watchmadar.platforms.windows import WindowsPlatform  # noqa: E402

FAKE_SSH = ROOT / "tests" / "fake_cluster" / "ssh"


class SettingsValidationTest(unittest.TestCase):
    def setUp(self):
        saved_vars = dict(vars(settings.CURRENT))
        saved_vars["project_scan_dirs"] = list(settings.CURRENT.project_scan_dirs)
        self.saved = settings.Settings(**saved_vars)

    def tearDown(self):
        for key, value in vars(self.saved).items():
            setattr(settings.CURRENT, key, list(value) if isinstance(value, list) else value)

    def test_invalid_values_are_ignored_or_clamped(self):
        settings.apply_settings({
            "ssh_host": "login.example.org",
            "ssh_port": "2222",
            "ssh_timeout": 5,
            "refresh_ms": 30000,
            "project_scan_dirs": ["/dpc/kuex0095/100069958_ku/", "/dpc/kuex0095", "/etc/passwd", "/dpc/kuex0095/100069958_ku"],
            "notify_jobs": False,
            "notify_gpu_idle_min": 4,
            "notify_quota": False,
        })
        settings.apply_settings({
            "ssh_host": "-oProxyCommand=x",
            "ssh_user": "a b",
            "ssh_port": "99999",
            "ssh_timeout": 999,
            "refresh_ms": 1234,
            "notify_jobs": "yes",
            "notify_gpu_idle_min": 3,
            "notify_quota": 1,
        })
        current = settings.get_settings()
        self.assertEqual(current["ssh_host"], "login.example.org")
        self.assertEqual(current["ssh_port"], "2222")
        self.assertEqual(current["ssh_timeout"], 60.0)
        self.assertEqual(current["refresh_ms"], 30000)
        self.assertEqual(current["project_scan_dirs"], ["/dpc/kuex0095/100069958_ku"])
        self.assertFalse(current["notify_jobs"])
        self.assertEqual(current["notify_gpu_idle_min"], 4)
        self.assertFalse(current["notify_quota"])

    def test_save_and_load_round_trip(self):
        path = Path(tempfile.mkdtemp()) / "settings.local.json"
        with mock.patch.object(settings, "_settings_file", path):
            settings.apply_settings({
                "ssh_user": "alice",
                "refresh_ms": 120000,
                "project_scan_dirs": ["/dpc/kuex0095/100069958_ku", "/dpc/teach0030/100069958"],
            })
            self.assertEqual(settings.save_settings(), "")
            saved_json = json.loads(path.read_text())
            self.assertEqual(saved_json["ssh_user"], "alice")
            self.assertEqual(saved_json["project_scan_dirs"], ["/dpc/kuex0095/100069958_ku", "/dpc/teach0030/100069958"])
            settings.CURRENT.ssh_user = ""
            settings.CURRENT.project_scan_dirs = []
            settings.load_saved_settings()
            self.assertEqual(settings.CURRENT.ssh_user, "alice")
            self.assertEqual(settings.CURRENT.project_scan_dirs, ["/dpc/kuex0095/100069958_ku", "/dpc/teach0030/100069958"])

    def test_connected_cache_ttl_respects_short_refresh_intervals(self):
        from watchmadar import collector

        settings.apply_settings({"refresh_ms": 15000})
        self.assertEqual(collector._connected_cache_ttl(), 12.0)
        settings.apply_settings({"refresh_ms": 30000})
        self.assertEqual(collector._connected_cache_ttl(), 24.0)
        settings.apply_settings({"refresh_ms": 60000})
        self.assertEqual(collector._connected_cache_ttl(), 48.0)
        settings.apply_settings({"refresh_ms": 300000})
        self.assertEqual(collector._connected_cache_ttl(), 50.0)
        settings.apply_settings({"refresh_ms": 0})
        self.assertEqual(collector._connected_cache_ttl(), 50.0)

    def test_disconnected_payload_includes_empty_history_and_null_probe_ms(self):
        from watchmadar import collector

        disc = collector.disconnected_payload("err")
        self.assertIsNone(disc["cluster"]["probe_ms"])
        self.assertEqual(disc["cluster"]["util_history"], [])


class PlatformPathsTest(unittest.TestCase):
    def test_data_dirs(self):
        home = Path.home()
        self.assertEqual(MacPlatform().data_dir(), home / "Library" / "Application Support" / "MadarDashboard")
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/xdg"}):
            self.assertEqual(LinuxPlatform().data_dir(), Path("/xdg") / "madar-dashboard")
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": "C:/Users/x/AppData/Local"}):
            self.assertEqual(WindowsPlatform().data_dir(), Path("C:/Users/x/AppData/Local") / "MadarDashboard")

    def _resolve(self, platform, frozen: bool, app_dir: Path, data_dir: Path) -> Path:
        env = {k: v for k, v in os.environ.items() if k != "MADAR_SETTINGS_FILE"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(platforms, "current", return_value=platform), \
                mock.patch.object(paths, "IS_FROZEN", frozen), \
                mock.patch.object(paths, "APP_DIR", app_dir), \
                mock.patch.object(paths, "DATA_DIR", data_dir):
            return paths.resolve_settings_file()

    def test_settings_location_per_platform(self):
        app_dir = Path(tempfile.mkdtemp())  # writable, like an install folder or a checkout
        data_dir = Path(tempfile.mkdtemp()) / "data"
        # From source: next to the code on every platform (documented, git-ignored).
        self.assertEqual(self._resolve(MacPlatform(), False, app_dir, data_dir), app_dir / "settings.local.json")
        self.assertEqual(self._resolve(WindowsPlatform(), False, app_dir, data_dir), app_dir / "settings.local.json")
        # Frozen desktop sidecar on every platform: always in per-user data_dir, never inside the app/install dir.
        self.assertEqual(self._resolve(WindowsPlatform(), True, app_dir, data_dir), data_dir / "settings.local.json")
        self.assertEqual(self._resolve(MacPlatform(), True, app_dir, data_dir), data_dir / "settings.local.json")
        self.assertEqual(self._resolve(LinuxPlatform(), True, app_dir, data_dir), data_dir / "settings.local.json")
        self.assertTrue(data_dir.is_dir())

    def test_explicit_settings_file_wins(self):
        with mock.patch.dict(os.environ, {"MADAR_SETTINGS_FILE": "/somewhere/s.json"}):
            self.assertEqual(paths.resolve_settings_file(), Path("/somewhere/s.json"))


@unittest.skipIf(os.name == "nt", "POSIX lock")
class PosixGuardTest(unittest.TestCase):
    def test_second_guard_is_refused_until_release(self):
        folder = Path(tempfile.mkdtemp())
        first = PosixInstanceGuard(folder / "instance.json")
        self.assertTrue(first.acquire())
        first.write_instance_info("http://127.0.0.1:1")
        second = PosixInstanceGuard(folder / "instance.json")
        self.assertFalse(second.acquire())
        self.assertTrue(second.already_running)
        first.release()
        self.assertFalse((folder / "instance.json").exists())
        third = PosixInstanceGuard(folder / "instance.json")
        self.assertTrue(third.acquire())
        third.release()


class SshSubprocessHygieneTest(unittest.TestCase):
    def test_ssh_detaches_stdin_from_sidecar_pipe(self):
        """Inheriting the sidecar's watched stdin pipe deadlocks OpenSSH on Windows."""
        from watchmadar import ssh

        fake = subprocess.CompletedProcess(["ssh"], 0, stdout="USER|alice\nHOST|login\nSLURM|yes\n", stderr="")
        with mock.patch("subprocess.run", return_value=fake) as run_mock:
            ssh.run_remote("echo ok", timeout=5, persistent=False)
            self.assertEqual(run_mock.call_args.kwargs.get("stdin"), subprocess.DEVNULL)
            ssh.test_connection({"ssh_host": "madar"})
            self.assertEqual(run_mock.call_args.kwargs.get("stdin"), subprocess.DEVNULL)

    def test_probe_timeout_error_does_not_dump_command(self):
        from watchmadar import collector

        err = subprocess.TimeoutExpired(cmd=["ssh", "madar", "secret_long_remote_script"], timeout=20)
        with mock.patch.object(collector, "_collect_ssh_metrics", side_effect=err):
            payload = collector._run_probe_singleflight()
        self.assertFalse(payload["cluster"]["connected"])
        self.assertEqual(payload["cluster"]["data_error"], "SSH probe timed out after 20s")

    def test_ssh_multiplex_options_respect_platform_and_override(self):
        from watchmadar import ssh

        with mock.patch.dict(os.environ, {"MADAR_SSH_MULTIPLEX": "0"}):
            self.assertEqual(ssh._multiplex_options(), [])
        short_dir = Path(tempfile.mkdtemp(prefix="wm-"))
        try:
            with mock.patch.dict(os.environ, {"MADAR_SSH_MULTIPLEX": "1"}), \
                    mock.patch.object(ssh, "_control_socket_dir", return_value=short_dir):
                opts = ssh._multiplex_options()
                self.assertIn("ControlMaster=auto", opts)
                self.assertIn("ControlPersist=120", opts)
                self.assertTrue(any(item.startswith("ControlPath=") and item.endswith("%C") for item in opts))
        finally:
            short_dir.rmdir()

    def test_a_hanging_command_does_not_hold_up_reset_and_stats(self):
        """Saving the settings waited for the SSH timeout while a probe was stuck."""
        from watchmadar import ssh

        session = ssh._PersistentSshSession()
        never_answers = [sys.executable, "-c", "import sys; sys.stdin.read()"]
        outcome = []

        def run():
            try:
                outcome.append(session.run("true", timeout=30))
            except Exception as exc:  # the thread must hand over whatever happened
                outcome.append(exc)

        worker = threading.Thread(target=run, daemon=True)
        with mock.patch.object(ssh, "ssh_persistent_command", return_value=never_answers):
            worker.start()
            deadline = time.monotonic() + 10
            while not session.stats()["active"] and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(session.stats()["active"])
            started = time.monotonic()
            session.reset()
            worker.join(10)
            self.assertLess(time.monotonic() - started, 10)
        # The command failed; it was not sent again, to what may now be another host.
        self.assertIsInstance(outcome[0], RuntimeError)
        self.assertEqual((session.stats()["active"], session.stats()["connect_count"]), (False, 1))


class HostHeaderTest(unittest.TestCase):
    """A website whose name points at 127.0.0.1 (DNS rebinding) must not reach the API."""

    @classmethod
    def setUpClass(cls):
        from watchmadar import http_server

        cls.server = http_server.bind_free_port("127.0.0.1", 18990)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def status(self, host: str | None, method: str = "GET", path: str = "/api/version", body: bytes = b"") -> int:
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            conn.putrequest(method, path, skip_host=True)
            if host is not None:
                conn.putheader("Host", host)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            return conn.getresponse().status
        finally:
            conn.close()

    def test_addresses_and_own_names_are_answered(self):
        port = self.server.server_port
        for host in (f"127.0.0.1:{port}", f"localhost:{port}", "LOCALHOST.", f"[::1]:{port}", "192.168.1.20", socket.gethostname(), None):
            with self.subTest(host=host):
                self.assertEqual(self.status(host), 200)

    def test_foreign_names_are_refused_for_every_method(self):
        port = self.server.server_port
        for host in (f"evil.example:{port}", "evil.example", "localhost.evil.example", "127.0.0.1.evil.example", ""):
            with self.subTest(host=host):
                self.assertEqual(self.status(host), 403)
                self.assertEqual(self.status(host, "HEAD"), 403)
        with mock.patch.object(settings, "apply_settings", side_effect=AssertionError("settings changed")):
            self.assertEqual(self.status("evil.example", "POST", "/api/settings", b'{"refresh_ms": 30000}'), 403)

    def test_the_refusal_reaches_a_client_that_is_still_sending(self):
        """Windows drops an answer that has not been read yet when the connection is reset."""
        head = "POST /api/settings HTTP/1.1\r\nHost: {}\r\nContent-Type: {}\r\nContent-Length: 2\r\n\r\n"
        for status, host, content_type in ((403, "evil.example", "application/json"), (415, "localhost", "text/plain")):
            with self.subTest(status=status):
                with socket.create_connection(("127.0.0.1", self.server.server_port), timeout=10) as conn:
                    conn.sendall(head.format(host, content_type).encode())
                    time.sleep(0.2)  # by now the server has answered
                    conn.sendall(b"{}")
                    with conn.makefile("rb") as answer:
                        self.assertIn(str(status).encode(), answer.readline())

    def test_any_name_works_once_the_server_is_open_to_the_network(self):
        from watchmadar import http_server

        self.assertTrue(self.server.local_only)
        with mock.patch.object(self.server, "local_only", False):
            self.assertEqual(self.status("mypc.lan"), 200)
        with mock.patch.object(http_server.socketserver.TCPServer, "server_bind"):  # without really opening a port
            server = http_server.DashboardServer(("0.0.0.0", 0), http_server.DashboardHandler, bind_and_activate=False)
            server.server_bind()
        server.server_close()
        self.assertFalse(server.local_only)


class ServerBindTest(unittest.TestCase):
    def test_bind_skips_the_reverse_dns_lookup(self):
        """HTTPServer's socket.getfqdn() stalled start-up ~30 s on macOS CI; it must not run."""
        from watchmadar import http_server

        with mock.patch("socket.getfqdn", side_effect=AssertionError("reverse DNS lookup during bind")):
            server = http_server.bind_free_port("127.0.0.1", 18970)
        try:
            self.assertEqual(server.server_name, "127.0.0.1")
            self.assertGreaterEqual(server.server_port, 18970)
        finally:
            server.server_close()

    def test_stdin_eof_still_shuts_down_when_stdout_pipe_is_broken(self):
        """If the desktop app is force-killed, stdout closes together with stdin."""
        from watchmadar import cli

        r_fd, w_fd = os.pipe()
        reader = os.fdopen(r_fd, "rb", buffering=0)
        fake_stdin = mock.Mock(buffer=reader)
        server = mock.Mock()
        try:
            with mock.patch.object(sys, "stdin", fake_stdin), \
                    mock.patch("builtins.print", side_effect=BrokenPipeError("broken stdout")):
                self.assertTrue(cli._shutdown_when_stdin_closes(server))
                os.close(w_fd)
                w_fd = -1
                deadline = time.monotonic() + 5
                while not server.shutdown.called and time.monotonic() < deadline:
                    time.sleep(0.02)
                server.shutdown.assert_called_once()
        finally:
            if w_fd >= 0:
                os.close(w_fd)
            reader.close()

    def test_scan_project_http_endpoint(self):
        from watchmadar import http_server

        server = http_server.bind_free_port("127.0.0.1", 18980)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            req_wrong_ct = urllib.request.Request(
                base + "/api/storage/scan-project",
                data=b"{}",
                method="POST",
                headers={"Content-Type": "text/plain"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req_wrong_ct, timeout=5)
            self.assertEqual(ctx.exception.code, 415)

            req_bad_type = urllib.request.Request(
                base + "/api/storage/scan-project",
                data=json.dumps({"path": 123}).encode(),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req_bad_type, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read())
            self.assertFalse(body["ok"])

            expected_scan = {
                "ok": True,
                "paths": ["/dpc/kuex0095/100069958_ku"],
                "scan_dirs": ["/dpc/kuex0095/100069958_ku"],
                "user_scans": {"/dpc/kuex0095/100069958_ku": {"scanning": True}},
            }
            with mock.patch.object(http_server, "trigger_project_du_scan", return_value=expected_scan) as scan_mock:
                req_ok = urllib.request.Request(
                    base + "/api/storage/scan-project",
                    data=json.dumps({"path": "/dpc/kuex0095/100069958_ku"}).encode(),
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req_ok, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read())
                self.assertEqual(body, expected_scan)
                scan_mock.assert_called_once_with("/dpc/kuex0095/100069958_ku")

            expected_add = {"ok": True, "path": "/dpc/kuex0095/100069958_ku", "scan_dirs": ["/dpc/kuex0095/100069958_ku"], "user_scans": {}}
            with mock.patch.object(http_server, "add_project_scan_dir", return_value=expected_add) as add_mock:
                req_add = urllib.request.Request(
                    base + "/api/storage/project-dirs",
                    data=json.dumps({"action": "add", "path": "/dpc/kuex0095/100069958_ku"}).encode(),
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req_add, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read())
                self.assertEqual(body, expected_add)
                add_mock.assert_called_once_with("/dpc/kuex0095/100069958_ku")

            expected_rm = {"ok": True, "path": "/dpc/kuex0095/100069958_ku", "scan_dirs": [], "user_scans": {}}
            with mock.patch.object(http_server, "remove_project_scan_dir", return_value=expected_rm) as rm_mock:
                req_rm = urllib.request.Request(
                    base + "/api/storage/project-dirs",
                    data=json.dumps({"action": "remove", "path": "/dpc/kuex0095/100069958_ku"}).encode(),
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req_rm, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read())
                self.assertEqual(body, expected_rm)
                rm_mock.assert_called_once_with("/dpc/kuex0095/100069958_ku")

            req_bad_action = urllib.request.Request(
                base + "/api/storage/project-dirs",
                data=json.dumps({"action": "noop", "path": "/dpc/kuex0095/x"}).encode(),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req_bad_action, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read())
            self.assertFalse(body["ok"])

            with urllib.request.urlopen(base + "/api/version", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                ver_body = json.loads(resp.read())
            self.assertIn("version", ver_body)
            self.assertTrue(ver_body["releases_url"].startswith("https://github.com/"))

            with mock.patch.object(http_server, "load_job_history", return_value={"ok": True, "days": 14, "jobs": [], "summary": {}}) as hist_mock:
                with urllib.request.urlopen(base + "/api/jobs/history?days=14&force=1", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    hist_body = json.loads(resp.read())
                self.assertTrue(hist_body["ok"])
                hist_mock.assert_called_once_with(days=14, force=True)

            with mock.patch.object(http_server, "inspect_user_job", return_value={"ok": True, "job": {"id": "4815160"}}) as insp_mock:
                with urllib.request.urlopen(base + "/api/jobs/inspect?id=4815160&lines=150", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    insp_body = json.loads(resp.read())
                self.assertTrue(insp_body["ok"])
                insp_mock.assert_called_once_with(job_id="4815160", max_lines=150)

            with urllib.request.urlopen(base + "/api/events?since=0", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                ev_body = json.loads(resp.read())
            self.assertTrue(ev_body["ok"])
            self.assertIn("events", ev_body)
        finally:
            server.shutdown()
            server.server_close()


@unittest.skipIf(os.name == "nt", "the fake cluster's command stubs are bash scripts")
class SidecarProtocolTest(unittest.TestCase):
    """What the desktop app relies on: a READY line, and exit when stdin closes."""

    def test_ready_line_and_exit_on_stdin_eof(self):
        env = dict(os.environ, MADAR_SSH_BIN=str(FAKE_SSH), MADAR_SSH_CONFIG="",
                   MADAR_SETTINGS_FILE=str(Path(tempfile.mkdtemp()) / "s.json"))
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "server.py"), "--sidecar", "--port", "18950"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
        )
        try:
            ready = None
            deadline = time.monotonic() + 60  # generous for slow CI machines
            while ready is None and time.monotonic() < deadline:
                line = proc.stdout.readline().decode("utf-8")
                if not line:
                    break
                if line.startswith("WATCHMADAR_READY "):
                    ready = json.loads(line.split(" ", 1)[1])
            self.assertIsNotNone(ready, "no READY line")
            self.assertEqual(set(ready), {"url", "port", "pid", "version", "settings_file", "data_dir"})
            with urllib.request.urlopen(ready["url"] + "/health", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=15), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            for stream in (proc.stdin, proc.stdout):
                if not stream.closed:
                    stream.close()


if __name__ == "__main__":
    unittest.main()
