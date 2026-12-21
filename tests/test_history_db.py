"""Unit tests for the SQLite local time-series store and persistent SSH mux."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))

from watchmadar import collector, history_db, http_server, settings, ssh  # noqa: E402


class HistoryDbTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="wm-db-test-"))
        self.db_path = self.tmpdir / "watchmadar.db"
        self.env_patch = mock.patch.dict(os.environ, {"MADAR_DB_FILE": str(self.db_path)})
        self.env_patch.start()
        history_db.close()

    def tearDown(self):
        history_db.close()
        self.env_patch.stop()

    def test_snapshots_are_isolated_by_scope(self):
        history_db.save_snapshot("madar|alice|", "metrics", {"cluster": {"connected": True, "gpu_idle": 5}}, saved_at=1000.0)
        history_db.save_snapshot("madar|alice|", "home_du", {"home_kb": 1024, "subdirs": [{"name": "exp"}], "timed_out_dirs": []})
        history_db.save_snapshot("madar|alice|", "project_du", {"used_gb": 12.5, "subdirs": []}, subkey="/dpc/kuex0095/alice")
        history_db.save_snapshot("madar|alice|", "project_du", {"used_gb": 4.0, "subdirs": []}, subkey="/dpc/kuex0095/old")
        history_db.delete_snapshot("madar|alice|", "project_du", subkey="/dpc/kuex0095/old")

        snap = history_db.load_snapshot("madar|alice|", "metrics")
        self.assertIsNotNone(snap)
        self.assertEqual(snap["payload"]["cluster"]["gpu_idle"], 5)
        self.assertIsNone(history_db.load_snapshot("fail-auth||", "metrics"))

        projs = history_db.load_snapshots_by_kind("madar|alice|", "project_du")
        self.assertEqual(len(projs), 1)
        self.assertEqual(projs[0]["subkey"], "/dpc/kuex0095/alice")

    def test_heatmap_aggregates_7x24_in_requested_timezone(self):
        scope = "madar|alice|"
        # 2026-01-05 00:00:00 UTC is Monday. In UTC+4 (+240 min), that is Monday 04:00.
        base_ts = 1767571200.0
        history_db.record_cluster_sample(scope, {"connected": True, "gpu_total": 56, "gpu_online": 48, "gpu_allocated": 24, "gpu_idle": 24, "gpu_stranded": 4, "gpu_utilization": 50, "active_jobs": 5, "queued_jobs": 2}, ts=base_ts)
        # Same 5-min bucket overwrites instead of duplicating.
        history_db.record_cluster_sample(scope, {"connected": True, "gpu_total": 56, "gpu_online": 48, "gpu_allocated": 20, "gpu_idle": 28, "gpu_stranded": 4, "gpu_utilization": 42, "active_jobs": 4, "queued_jobs": 1}, ts=base_ts + 60)
        # Peak slot: Monday 14:00 local (+10h from 04:00).
        history_db.record_cluster_sample(scope, {"connected": True, "gpu_total": 56, "gpu_online": 48, "gpu_allocated": 48, "gpu_idle": 0, "gpu_stranded": 0, "gpu_utilization": 100, "active_jobs": 12, "queued_jobs": 9}, ts=base_ts + 10 * 3600)

        hm = history_db.build_heatmap(scope, days=30, tz_offset_min=240, now_ts=base_ts + 12 * 3600)
        self.assertEqual(hm["total_samples"], 2)
        self.assertEqual(hm["days_covered"], 1)
        self.assertEqual(hm["best_window"]["day"], 0)
        self.assertEqual(hm["best_window"]["hour"], 4)
        self.assertEqual(hm["best_window"]["avg_usable_idle"], 24.0)
        self.assertEqual(hm["peak_window"]["day"], 0)
        self.assertEqual(hm["peak_window"]["hour"], 14)
        self.assertEqual(hm["peak_window"]["avg_util"], 100.0)

    def test_quota_trends_compute_growth_eta_soft_eta_flat_and_collecting(self):
        scope = "madar|alice|"
        t0 = 1767571200.0
        # $HOME grows +2 GB/day over 4 days (30 -> 38 GB / 50 GB => 6 days remaining).
        for day in range(5):
            history_db.record_quota_samples(
                scope,
                {
                    "quota_source": "cluster_quota",
                    "home_used_gb": 30.0 + day * 2.0,
                    "home_quota_gb": 50.0,
                    "project": {
                        "quotas": [
                            {
                                "name": "kuex0095",
                                "used_gb": 800.0 + day * 10.0,
                                "quota_gb": 1024.0,
                                "soft_quota_gb": 900.0,
                            },
                            {
                                "name": "flatproj",
                                "used_gb": 50.0,
                                "quota_gb": 500.0,
                            },
                        ]
                    },
                },
                ts=t0 + day * 86400.0,
            )
        # Personal dir has only 1 sample => collecting.
        history_db.record_project_dir_sample(scope, "/dpc/kuex0095/alice", 15.0, ts=t0 + 4 * 86400.0)

        trends = history_db.build_quota_trends(scope, days=14, now_ts=t0 + 4 * 86400.0 + 60)
        home = trends["home"]
        self.assertEqual(home["status"], "ready")
        self.assertEqual(home["confidence"], "high")
        self.assertEqual(home["trend"], "growing")
        self.assertAlmostEqual(home["daily_gb"], 2.0, places=2)
        self.assertAlmostEqual(home["eta_days"], 6.0, places=1)

        proj_map = {p["label"]: p for p in trends["projects"]}
        self.assertAlmostEqual(proj_map["/dpc/kuex0095"]["daily_gb"], 10.0, places=2)
        self.assertAlmostEqual(proj_map["/dpc/kuex0095"]["soft_eta_days"], 6.0, places=1)
        self.assertAlmostEqual(proj_map["/dpc/kuex0095"]["eta_days"], 18.4, places=1)
        self.assertEqual(proj_map["/dpc/flatproj"]["trend"], "flat")
        self.assertIsNone(proj_map["/dpc/flatproj"]["eta_days"])

        self.assertEqual(len(trends["project_dirs"]), 1)
        self.assertEqual(trends["project_dirs"][0]["status"], "collecting")

        status = history_db.db_status(scope)
        self.assertTrue(status["enabled"])
        self.assertGreater(status["quota_samples"], 0)

    def test_db_failure_degrades_gracefully(self):
        bad_file = self.tmpdir / "not_a_dir"
        bad_file.write_text("blocker", encoding="utf-8")
        with mock.patch.dict(os.environ, {"MADAR_DB_FILE": str(bad_file / "watchmadar.db")}):
            history_db.close()
            self.assertFalse(history_db.save_snapshot("madar||", "metrics", {"cluster": {}}))
            self.assertIsNone(history_db.load_snapshot("madar||", "metrics"))
            self.assertFalse(history_db.db_status("madar||")["enabled"])

    def test_collector_hydrates_persisted_du_without_skipping_next_scan(self):
        saved_scope = collector._DU_HYDRATED_SCOPE
        saved_du = dict(collector._DU_CACHE)
        saved_dirs = list(settings.CURRENT.project_scan_dirs)
        saved_proj = dict(collector._PROJECT_DU_CACHE)
        try:
            scope = history_db.scope_key()
            history_db.save_snapshot(scope, "home_du", {"home_kb": 2048, "subdirs": [{"name": "models", "used_gb": 0.002, "used_mb": 2.0, "share_pct": 100.0}], "timed_out_dirs": []})
            history_db.save_snapshot(scope, "project_du", {"project": "kuex0095", "path": "/dpc/kuex0095/exp", "scanning": True, "scanned": True, "exists": True, "used_gb": 9.5, "used_mb": 9728.0, "used_tb": 0.009, "subdirs": [], "subdir_count": 0, "other_count": 0, "other_gb": 0.0, "timed_out_dirs": [], "truncated": False, "error": "", "scanned_at": "2026-01-05T00:00:00+00:00"}, subkey="/dpc/kuex0095/exp")
            settings.CURRENT.project_scan_dirs = ["/dpc/kuex0095/exp"]
            collector._DU_HYDRATED_SCOPE = ""
            collector._DU_CACHE.update({"at": 0.0, "home_kb": 0, "subdirs": [], "timed_out_dirs": [], "scanning": False})
            collector._PROJECT_DU_CACHE.clear()

            collector._hydrate_persisted_du()
            self.assertEqual(collector._DU_CACHE["at"], 0.0)
            self.assertEqual(collector._DU_CACHE["home_kb"], 2048)
            self.assertEqual(collector._DU_CACHE["subdirs"][0]["name"], "models")
            self.assertIn("/dpc/kuex0095/exp", collector._PROJECT_DU_CACHE)
            self.assertFalse(collector._PROJECT_DU_CACHE["/dpc/kuex0095/exp"]["scanning"])
        finally:
            collector._DU_HYDRATED_SCOPE = saved_scope
            collector._DU_CACHE.update(saved_du)
            settings.CURRENT.project_scan_dirs = saved_dirs
            collector._PROJECT_DU_CACHE.clear()
            collector._PROJECT_DU_CACHE.update(saved_proj)


class PersistentSshSessionTest(unittest.TestCase):
    def tearDown(self):
        ssh.reset_sessions()

    def test_persistent_session_reuses_single_process_and_resets_cleanly(self):
        # Tiny cross-platform Python stub emulating `ssh -T <host> "exec /bin/sh"`:
        # executes the heredoc'd payload locally with markers, proving reuse & framing.
        stub_code = textwrap.dedent("""
            import sys
            buf = []
            while True:
                line = sys.stdin.readline()
                if not line:
                    break
                buf.append(line)
                if line.startswith("unset __wm_cmd __wm_rc"):
                    script = "".join(buf)
                    buf.clear()
                    # Extract begin / end / command text between heredoc markers.
                    begin = script.split("printf '%s\\\\n' '", 1)[1].split("'", 1)[0]
                    end = script.split("printf '\\\\n%s:%d\\\\n' '", 1)[1].split("'", 1)[0]
                    heredoc = script.split("<<'", 1)[1].split("'", 1)[0]
                    body = script.split(heredoc + "'\\n", 1)[1].split("\\n" + heredoc + "\\n", 1)[0]
                    out = sys.stdout.buffer
                    out.write((begin + "\\n").encode("utf-8"))
                    if body == "FAIL_CMD":
                        sys.stderr.write("boom\\n")
                        sys.stderr.flush()
                        rc = 7
                    elif body == "NO_NL":
                        out.write(b"raw-no-newline")
                        rc = 0
                    elif body == "EMPTY":
                        rc = 0
                    elif body == "SLEEP_HANG":
                        import time
                        time.sleep(5)
                        rc = 0
                    else:
                        out.write(("echo:" + body + "\\n").encode("utf-8"))
                        rc = 0
                    out.write(("\\n" + end + ":" + str(rc) + "\\n").encode("utf-8"))
                    out.flush()
        """)
        def fake_cmd(*_args, **_kwargs):
            return [sys.executable, "-u", "-c", stub_code]

        with mock.patch.dict(os.environ, {"MADAR_SSH_MULTIPLEX": "persistent"}), \
                mock.patch.object(ssh, "ssh_persistent_command", side_effect=fake_cmd):
            self.assertEqual(ssh.run_remote("line1\nline2", timeout=5), "echo:line1\nline2\n")
            self.assertEqual(ssh.run_remote("NO_NL", timeout=5), "raw-no-newline")
            self.assertEqual(ssh.run_remote("EMPTY", timeout=5), "")
            with self.assertRaises(RuntimeError) as ctx:
                ssh.run_remote("FAIL_CMD", timeout=5)
            self.assertIn("(7)", str(ctx.exception))
            self.assertIn("boom", str(ctx.exception))

            stats = ssh.transport_stats()
            self.assertEqual(stats["mode"], "persistent")
            self.assertTrue(stats["active"])
            self.assertEqual(stats["connect_count"], 1)
            self.assertEqual(stats["reused_calls"], 3)

            with self.assertRaises(subprocess.TimeoutExpired):
                ssh.run_remote("SLEEP_HANG", timeout=0.25)
            self.assertFalse(ssh.transport_stats()["active"])

            # Next call transparently spawns a fresh persistent session and succeeds.
            self.assertEqual(ssh.run_remote("RECOVER", timeout=5), "echo:RECOVER\n")
            self.assertEqual(ssh.transport_stats()["connect_count"], 2)

            ssh.reset_sessions()
            self.assertFalse(ssh.transport_stats()["active"])

    def test_insights_and_snapshot_endpoints(self):
        import threading

        server = http_server.bind_free_port("127.0.0.1", 18990)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with mock.patch.object(http_server, "get_insights", return_value={"ok": True, "db": {"enabled": True}}) as ins_mock:
                with urllib.request.urlopen(base + "/api/insights?days=7&tz_offset=240", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read())
                self.assertTrue(body["ok"])
                ins_mock.assert_called_once_with(days=7, tz_offset_min=240)

            with mock.patch.object(http_server, "get_offline_snapshot", return_value={"ok": True, "has_snapshot": False, "payload": None}):
                with urllib.request.urlopen(base + "/api/snapshot", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    snap = json.loads(resp.read())
                self.assertTrue(snap["ok"])
                self.assertFalse(snap["has_snapshot"])
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
