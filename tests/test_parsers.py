"""Unit tests for the pure parsers, using the fake cluster's canned Slurm output."""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))

from watchmadar import collector, remote, settings, slurm, storage  # noqa: E402

DATA = ROOT / "tests" / "fake_cluster" / "data"


def fixture(name: str) -> str:
    return (DATA / name).read_text(encoding="utf-8")


class KeyValueTest(unittest.TestCase):
    def test_values_with_spaces_end_at_the_next_key(self):
        fields = slurm.parse_kv_line("NodeName=gpu-05 State=IDLE+DRAIN Reason=GPU ECC errors, replacing card [hpcops@2026-12-08T09:12:44]")
        self.assertEqual(fields["State"], "IDLE+DRAIN")
        self.assertEqual(fields["Reason"], "GPU ECC errors, replacing card [hpcops@2026-12-08T09:12:44]")

    def test_numbers_fall_back_to_default(self):
        self.assertEqual(slurm.to_int("12.7"), 12)
        self.assertEqual(slurm.to_int("N/A", 5), 5)
        self.assertEqual(slurm.to_float(None), 0.0)

    def test_gpu_request_forms(self):
        self.assertEqual(slurm.gpu_request("gres/gpu:h200:4"), 4)
        self.assertEqual(slurm.gpu_request("gres/gpu:2"), 2)
        self.assertEqual(slurm.gpu_request("gres/gpu"), 1)
        self.assertEqual(slurm.gpu_request("N/A"), 0)

    def test_duration_hours(self):
        self.assertEqual(slurm.parse_duration_hours("7-00:00:00"), 168.0)
        self.assertEqual(slurm.parse_duration_hours("01:30:00"), 1.5)
        self.assertEqual(slurm.parse_duration_hours(""), 168.0)

    def test_parse_slurm_seconds(self):
        self.assertEqual(slurm.parse_slurm_seconds("52:10"), 52 * 60 + 10)
        self.assertEqual(slurm.parse_slurm_seconds("12:00:00"), 12 * 3600)
        self.assertEqual(slurm.parse_slurm_seconds("1-02:13:44"), 86400 + 2 * 3600 + 13 * 60 + 44)
        self.assertIsNone(slurm.parse_slurm_seconds("UNLIMITED"))
        self.assertIsNone(slurm.parse_slurm_seconds(""))

    def test_expand_nodelist_and_array_task_count(self):
        self.assertEqual(slurm.expand_nodelist("gpu-[01-02,04],gpu-08"), ["gpu-01", "gpu-02", "gpu-04", "gpu-08"])
        self.assertEqual(slurm.expand_nodelist("(null)"), [])
        self.assertEqual(slurm.array_task_count("4815800_[2-6]"), 5)
        self.assertEqual(slurm.array_task_count("4815800_[1-10:2]"), 5)
        self.assertEqual(slurm.array_task_count("4815800_[1-100%4]"), 4)
        self.assertEqual(slurm.array_task_count("4815160"), 1)


class NodeStateTest(unittest.TestCase):
    def setUp(self):
        self.partitions = slurm.parse_partitions(fixture("partitions.txt"))

    def test_states(self):
        cases = {
            "DOWN*+NOT_RESPONDING": "down",
            "IDLE+DRAIN": "drain",
            "MIXED+MAINT": "drain",
            "IDLE+RESERVED": "reserved",
            "IDLE+PLANNED": "normal",
            "MIXED": "normal",
        }
        for state, mode in cases.items():
            with self.subTest(state=state):
                self.assertEqual(slurm.classify_node_state(state, "", ["gpu"], self.partitions)["mode"], mode)

    def test_node_only_in_restricted_partition(self):
        info = slurm.classify_node_state("MIXED", "", ["gpu-admin"], self.partitions)
        self.assertEqual(info["mode"], "restricted")
        self.assertIn("hpcadmin", info["reason_short"])

    def test_bracketed_reason_suffix_is_dropped(self):
        info = slurm.classify_node_state("IDLE+DRAIN", "Kill task failed [root@2026-12-08T09:00:00]", ["gpu"], self.partitions)
        self.assertEqual(info["reason_short"], "Kill task failed")


class ClusterParsingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.partitions = slurm.parse_partitions(fixture("partitions.txt"))
        cls.config = slurm.parse_priority_config(fixture("config.txt"))
        cls.sprio = slurm.parse_sprio(fixture("sprio.txt"))
        cls.accounts, cls.user_rows = slurm.parse_sshare(fixture("sshare.txt"))
        cls.jobs = slurm.parse_jobs(fixture("squeue.txt"), sprio_map=cls.sprio, accounts_share=cls.accounts, weights=cls.config["weights"])
        cls.nodes, cls.gpus = slurm.parse_nodes(fixture("nodes.txt"), cls.jobs, cls.partitions)

    def test_priority_config(self):
        self.assertEqual(self.config["weights"]["fairshare"], 50000)
        self.assertEqual(self.config["age_points_per_hour"], 5.95)
        self.assertEqual(self.config["max_age_days"], 7.0)

    def test_cpu_only_nodes_are_skipped(self):
        self.assertNotIn("cpu-01", [node["name"] for node in self.nodes])
        self.assertEqual(len(self.gpus), 9 * 8)

    def test_stranded_gpus_when_cpus_run_out(self):
        gpu03 = next(node for node in self.nodes if node["name"] == "gpu-03")
        self.assertEqual((gpu03["allocated"], gpu03["cpu_free"], gpu03["stranded_gpus"], gpu03["stranded_reason"]), (4, 4, 4, "cpu"))
        self.assertEqual(gpu03["mem_total_gb"], 1953.1)
        # jupyter on gpu-03 has 3:12:09 elapsed of 8:00:00 limit -> 4h 47m 51s left
        self.assertEqual(gpu03["next_free_seconds"], 8 * 3600 - (3 * 3600 + 12 * 60 + 9))

    def test_stranded_gpus_when_memory_runs_out(self):
        mem_starved_node = (
            "NodeName=gpu-99 Gres=gpu:h200:8(S:0-1) RealMemory=2000000 AllocMem=1980000 "
            "State=MIXED Partitions=gpu CfgTRES=cpu=64,mem=2000000M,gres/gpu=8 AllocTRES=cpu=8,mem=1980000M,gres/gpu=1"
        )
        nodes, _ = slurm.parse_nodes(mem_starved_node, [], self.partitions)
        self.assertEqual(len(nodes), 1)
        self.assertEqual((nodes[0]["allocated"], nodes[0]["stranded_gpus"], nodes[0]["stranded_reason"]), (1, 7, "mem"))

    def test_allocated_gpus_without_a_visible_job(self):
        # gpu-07's jobs run in a partition the dashboard does not list.
        owners = [gpu["process"] for gpu in self.gpus if gpu["node"] == "gpu-07" and gpu["status"] == "busy"]
        self.assertEqual(owners, ["Allocated by Slurm", "Allocated by Slurm"])

    def test_array_task_uses_the_base_job_priority(self):
        pending = next(job for job in self.jobs if job["id"] == "4815800_[2-6]")
        self.assertTrue(pending["prio_breakdown"]["in_sprio"])
        self.assertEqual(pending["prio_breakdown"]["age"], 950)
        self.assertEqual(pending["task_count"], 5)
        self.assertFalse(pending["eligible"])  # JobArrayTaskLimit

    def test_compound_and_permanent_pending_reasons_are_blocked(self):
        maint = next(job for job in self.jobs if job["id"] == "4815950")
        too_long = next(job for job in self.jobs if job["id"] == "4815970")
        self.assertFalse(maint["eligible"])
        self.assertFalse(too_long["eligible"])
        self.assertFalse(slurm.is_job_eligible("PENDING", "AssocGrpGRES"))
        self.assertTrue(slurm.is_job_eligible("PENDING", "Priority"))
        self.assertTrue(slurm.is_job_eligible("PENDING", "Resources"))

    def test_multinode_and_cpu_only_jobs_on_gpu_nodes(self):
        raw_queue = (
            "5001|ddp-16|alice|gpu|gres/gpu:h200:8|1:00:00|RUNNING|gpu-[01-02]|None|4000|kuex0095|normal|12:00:00|2|16\n"
            "5002|shell|bob|interactive|N/A|0:10:00|RUNNING|gpu-04|None|3000|kuex0095|normal|2:00:00|1|8\n"
        )
        jobs = slurm.parse_jobs(raw_queue)
        self.assertEqual(jobs[0]["gpus"], 16)
        self.assertEqual(jobs[0]["cpus"], 16)
        self.assertEqual(jobs[1]["gpus"], 0)
        self.assertEqual(jobs[1]["cpus"], 8)
        legacy = slurm.parse_jobs("5003|legacy|carol|gpu|gres/gpu:h200:1|0:05:00|RUNNING|gpu-04|None|3000|kuex0095|normal|1:00:00|1\n")
        self.assertEqual(legacy[0]["cpus"], 0)
        _, gpus = slurm.parse_nodes(fixture("nodes.txt"), jobs, self.partitions)
        gpu02_owners = [g["owner"] for g in gpus if g["node"] == "gpu-02" and g["status"] == "busy"]
        self.assertEqual(gpu02_owners, ["alice"] * 8)
        gpu04_busy = [g for g in gpus if g["node"] == "gpu-04" and g["status"] == "busy"]
        self.assertEqual(gpu04_busy, [])

    def test_job_missing_from_sprio_is_estimated(self):
        job = next(job for job in self.jobs if job["id"] == "4815980")
        breakdown = job["prio_breakdown"]
        self.assertFalse(breakdown["in_sprio"])
        self.assertEqual((breakdown["partition"], breakdown["fairshare"], breakdown["age"]), (1000, 1400, 0))

    def test_sshare_user_rows_inherit_account_usage(self):
        row = next(r for r in self.user_rows if r["user"] == "100012346")
        self.assertEqual(row["account_raw_usage"], self.accounts["kuex0095"]["raw_usage"])
        self.assertEqual(row["fairshare_points"], 3000)

    def test_zero_submit_limit_blocks_the_account(self):
        limits = slurm.parse_assoc_limits(fixture("assoc.txt"))
        self.assertEqual(slurm._submit_block(limits, "ku--default-g", "100012345"), "GrpSubmit=0")
        self.assertEqual(slurm._submit_block(limits, "kuex0095", "100012345"), "")

    def test_qos_rows(self):
        rows = slurm.build_qos_payload(fixture("qos.txt").splitlines(), fixture("my_qos.txt").splitlines(), fixture("squeue_mine.txt").splitlines())
        self.assertEqual([row["name"] for row in rows], ["normal", "gpu-short", "long", "debug"])
        normal = rows[0]
        self.assertEqual((normal["available"], normal["my_running"], normal["my_submitted"]), (True, 1, 3))
        self.assertIsNone(normal["max_jobs_per_user"])


class StorageTest(unittest.TestCase):
    def test_df_line(self):
        parsed = storage.parse_df_line(fixture("df_dpc.txt"), "/dpc")
        self.assertEqual(parsed["mount"], "/dpc")
        self.assertEqual(parsed["quota_tb"], 2000.0)
        self.assertEqual(parsed["used_tb"], 1200.0)
        self.assertIsNone(storage.parse_df_line("too short", "/x"))

    def test_parse_iec_size_bytes(self):
        self.assertEqual(storage.parse_iec_size_bytes("50.0G"), 50 * storage.GIB)
        self.assertEqual(storage.parse_iec_size_bytes("2.0T"), 2 * storage.TIB)
        self.assertEqual(storage.parse_iec_size_bytes("512M"), 512 * storage.MIB)
        self.assertEqual(storage.parse_iec_size_bytes("0"), 0)
        self.assertIsNone(storage.parse_iec_size_bytes("?"))

    def test_parse_disk_usage_banner(self):
        sample = (
            "\x1b[31mHPC Project: kuex0095 disk usage:\x1b[0m  [████████████████████] 99% (2.0T out of 2.0T) [over soft: 1.9T] at 2026-12-14 14:57\n"
            "HPC Project: teach0030 disk usage: [█████               ] 22% (452.6G out of 2.0T) at 2026-12-14 14:57\n"
            "User Home disk usage:              [████████████        ] 58% (29.2G out of 50.0G) at 2026-12-14 14:57\n"
            'To check your active usage of Home please use the command "du -hsx $HOME"\n'
        )
        parsed = storage.parse_disk_usage_banner(sample)
        self.assertEqual(parsed["updated_at"], "2026-12-14 14:57")
        self.assertEqual(parsed["home"]["used_gb"], 29.2)
        self.assertEqual(parsed["home"]["quota_gb"], 50.0)
        self.assertEqual(parsed["home"]["used_pct"], 58)
        self.assertEqual([p["name"] for p in parsed["projects"]], ["kuex0095", "teach0030"])
        kuex, teach = parsed["projects"]
        self.assertEqual(kuex["used_pct"], 99)
        self.assertTrue(kuex["over_soft"])
        self.assertEqual(kuex["soft_quota_label"], "1.9T")
        self.assertEqual(teach["used_pct"], 22)
        self.assertFalse(teach["over_soft"])
        self.assertAlmostEqual(teach["used_gb"], 452.6, places=2)

    def test_parse_disk_usage_banner_empty(self):
        self.assertEqual(storage.parse_disk_usage_banner(""), {"home": None, "projects": [], "updated_at": ""})

    def test_more_than_six_subdirs_fold_into_other(self):
        subdirs = [{"name": f"d{i}", "used_gb": 10 - i, "used_mb": (10 - i) * 1024, "share_pct": 10.0} for i in range(8)]
        paths = storage.build_user_paths(60.0, subdirs)
        self.assertEqual(len(paths), 6)
        self.assertEqual(paths[0]["path"], "~/d0")
        self.assertEqual(paths[-1]["name"], "其他")

    def test_timed_out_dir_surfaces_in_unaccounted_slice(self):
        subdirs = [{"name": "agentx_h200", "used_gb": 9.5, "used_mb": 9728.0, "share_pct": 32.5}]
        paths = storage.build_user_paths(29.2, subdirs, quota_gb=50.0, timed_out_dirs=["screening_sets_test"])
        self.assertEqual(len(paths), 2)
        self.assertEqual(paths[-1]["name"], "未完成扫描与其他")
        self.assertIn("screening_sets_test", paths[-1]["path"])
        self.assertAlmostEqual(paths[-1]["used_gb"], 19.7, places=2)

    def test_collector_du_parses_timeouts_and_prefers_cluster_quota(self):
        saved_du = dict(collector._DU_CACHE)
        saved_quota = dict(collector._QUOTA_CACHE)
        try:
            collector._DU_CACHE.update({"at": 0.0, "home_kb": 0, "subdirs": [], "timed_out_dirs": [], "scanning": False})
            collector._QUOTA_CACHE.update({"at": 0.0, "home": None, "projects": [], "updated_at": ""})
            collector._parse_and_store_du(
                "HOME_PATH|/home/u\nHOME_DIRS|\n10485760\t/home/u/agentx_h200\nTIMEOUT\t/home/u/screening_sets_test\n"
            )
            self.assertEqual(collector._DU_CACHE["timed_out_dirs"], ["screening_sets_test"])
            self.assertAlmostEqual(collector._DU_CACHE["subdirs"][0]["used_gb"], 10.0, places=3)

            # Without cluster quota, falls back to du sum.
            base = {"user": "u", "home_path": "/home/u", "mount": "/home"}
            st_du = collector._build_storage_with_du(base)
            self.assertEqual(st_du["quota_source"], "du")
            self.assertAlmostEqual(st_du["home_used_gb"], 10.0, places=3)

            # With cluster quota, authoritative total overrides incomplete du sum.
            collector._store_quota_banner(
                "User Home disk usage: [████████████        ] 58% (29.2G out of 50.0G) at 2026-12-14 14:57\n"
            )
            st_q = collector._build_storage_with_du(base)
            self.assertEqual(st_q["quota_source"], "cluster_quota")
            self.assertAlmostEqual(st_q["home_used_gb"], 29.2, places=3)
            self.assertAlmostEqual(st_q["du_used_gb"], 10.0, places=3)
            self.assertEqual(st_q["timed_out_dirs"], ["screening_sets_test"])
            self.assertEqual(st_q["users"][0]["used_gb"], st_q["home_used_gb"])
        finally:
            collector._DU_CACHE.update(saved_du)
            collector._QUOTA_CACHE.update(saved_quota)

    def test_normalize_project_scan_path(self):
        self.assertEqual(
            storage.normalize_project_scan_path("/dpc/kuex0095/100069958_ku/"),
            "/dpc/kuex0095/100069958_ku",
        )
        self.assertEqual(
            storage.normalize_project_scan_path("  /dpc/teach0030/100069958  "),
            "/dpc/teach0030/100069958",
        )
        self.assertEqual(
            storage.normalize_project_scan_path("/dpc/kuex0095/team/exp 01"),
            "/dpc/kuex0095/team/exp 01",
        )
        self.assertEqual(storage.project_name_from_path("/dpc/kuex0095/100069958_ku"), "kuex0095")
        for bad in (
            "",
            "/home/alice",
            "/dpc",
            "/dpc/",
            "/dpc/kuex0095",
            "/dpc/kuex0095/",
            "/dpc/kuex0095/..",
            "/dpc/../etc/passwd",
            "/dpc/kuex0095/a;id",
            "/dpc/kuex0095/$(whoami)",
            "/dpc/-bad/dir",
            "/dpc/kuex0095/-flag",
            "/dpc/kuex0095/a\\b",
        ):
            self.assertIsNone(storage.normalize_project_scan_path(bad), bad)

    def test_parse_project_du_output_normal_and_other_rollup(self):
        lines = ["USER_PATH|/dpc/kuex0095/100069958_ku", "EXISTS|yes", "USER_DIRS|"]
        for i in range(12):
            kb = (12 - i) * 1024 * 1024  # 12 GiB down to 1 GiB
            lines.append(f"{kb}\t/dpc/kuex0095/100069958_ku/dir_{i:02d}")
        parsed = storage.parse_project_du_output("\n".join(lines), target_path="/dpc/kuex0095/100069958_ku")
        self.assertTrue(parsed["exists"])
        self.assertEqual(parsed["error"], "")
        self.assertEqual(parsed["project"], "kuex0095")
        self.assertEqual(parsed["path"], "/dpc/kuex0095/100069958_ku")
        self.assertEqual(parsed["subdir_count"], 12)
        self.assertEqual(len(parsed["subdirs"]), 10)
        self.assertEqual(parsed["other_count"], 2)
        self.assertAlmostEqual(parsed["other_gb"], 3.0, places=3)
        self.assertAlmostEqual(parsed["used_gb"], 78.0, places=3)
        self.assertEqual(parsed["subdirs"][0]["name"], "dir_00")
        self.assertAlmostEqual(parsed["subdirs"][0]["used_gb"], 12.0, places=3)

    def test_parse_project_du_output_missing_unreadable_empty_and_timeouts(self):
        missing = storage.parse_project_du_output(
            "USER_PATH|/dpc/teach0030/100069958\nEXISTS|no\n",
            target_path="/dpc/teach0030/100069958",
        )
        self.assertFalse(missing["exists"])
        self.assertEqual(missing["error"], "")
        self.assertEqual(missing["used_gb"], 0.0)

        unreadable = storage.parse_project_du_output(
            "USER_PATH|/dpc/kuex0095/100069958_ku\nEXISTS|unreadable\n",
            target_path="/dpc/kuex0095/100069958_ku",
        )
        self.assertTrue(unreadable["exists"])
        self.assertEqual(unreadable["error"], "permission_denied")

        empty = storage.parse_project_du_output(
            "USER_PATH|/dpc/kuex0095/100069958_ku\nEXISTS|yes\nUSER_DIRS|\n",
            target_path="/dpc/kuex0095/100069958_ku",
        )
        self.assertTrue(empty["exists"])
        self.assertEqual(empty["used_gb"], 0.0)
        self.assertEqual(empty["subdirs"], [])

        partial = storage.parse_project_du_output(
            "USER_PATH|/dpc/kuex0095/100069958_ku\nEXISTS|yes\nUSER_DIRS|\n"
            "2097152\t/dpc/kuex0095/100069958_ku/checkpoints\n"
            "TIMEOUT\t/dpc/kuex0095/100069958_ku/huge_dataset\n",
            target_path="/dpc/kuex0095/100069958_ku",
            truncated=True,
        )
        self.assertTrue(partial["exists"])
        self.assertTrue(partial["truncated"])
        self.assertEqual(partial["timed_out_dirs"], ["huge_dataset"])
        self.assertAlmostEqual(partial["used_gb"], 2.0, places=3)

    def test_trigger_project_du_scan_and_cache_sync(self):
        saved_cache = dict(collector._CACHE)
        saved_init = dict(collector._INIT_FS_CACHE)
        saved_quota = dict(collector._QUOTA_CACHE)
        saved_proj = dict(collector._PROJECT_DU_CACHE)
        saved_ver = collector._PROJECT_DU_VER
        saved_dirs = list(settings.CURRENT.project_scan_dirs)
        tmp_settings = Path(tempfile.mkdtemp()) / "settings.local.json"
        try:
            collector._PROJECT_DU_CACHE.clear()
            settings.CURRENT.project_scan_dirs = []
            collector._CACHE.update({"payload": None, "du_state": None})
            disconnected = collector.trigger_project_du_scan("all")
            self.assertFalse(disconnected["ok"])

            df_proj = storage.parse_df_line(fixture("df_dpc.txt"), "/dpc")
            collector._INIT_FS_CACHE.update({
                "initialized": True,
                "user": "100069958",
                "home_path": "/home/100069958",
                "df_home": storage.parse_df_line(fixture("df_home.txt"), "/home/100069958"),
                "df_project": df_proj,
                "project_dirs": ["/dpc/kuex0095", "/dpc/teach0030"],
                "project": storage.build_project_storage(df_proj, ["/dpc/kuex0095", "/dpc/teach0030"]),
            })
            collector._QUOTA_CACHE.update({"at": time.monotonic(), "home": None, "projects": [], "updated_at": ""})
            collector._CACHE.update({
                "at": time.monotonic(),
                "du_state": collector._current_du_state(),
                "payload": {
                    "cluster": {"connected": True, "storage_used_tb": 0.0, "storage_total_tb": 0.0},
                    "storage": {
                        "user": "100069958",
                        "home_path": "/home/100069958",
                        "mount": "/home",
                        "project": collector._INIT_FS_CACHE["project"],
                    },
                },
            })

            target_a = "/dpc/kuex0095/100069958_ku"
            target_b = "/dpc/teach0030/100069958"
            with mock.patch.object(settings, "_settings_file", tmp_settings):
                self.assertFalse(collector.add_project_scan_dir("/dpc/kuex0095")["ok"])
                self.assertFalse(collector.add_project_scan_dir("/etc/passwd")["ok"])
                added_a = collector.add_project_scan_dir(target_a + "/")
                added_b = collector.add_project_scan_dir(target_b)
                self.assertTrue(added_a["ok"])
                self.assertTrue(added_b["ok"])
                self.assertEqual(added_b["scan_dirs"], [target_a, target_b])

                self.assertFalse(collector.trigger_project_du_scan("/dpc/kuex0095/not_added")["ok"])

                fake_output = (
                    f"USER_PATH|{target_a}\nEXISTS|yes\nUSER_DIRS|\n"
                    f"5242880\t{target_a}/datasets\n"
                    f"1048576\t{target_a}/.cache\n"
                )
                with mock.patch.object(collector, "run_remote", return_value=fake_output) as run_mock:
                    res = collector.trigger_project_du_scan(target_a)
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["paths"], [target_a])
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        with collector._PROJECT_DU_LOCK:
                            entry = collector._PROJECT_DU_CACHE.get(target_a)
                            if entry and not entry["scanning"]:
                                break
                        time.sleep(0.02)
                    run_mock.assert_called_once()

                with collector._CACHE_LOCK:
                    collector._sync_cache_du_locked()
                    proj_payload = collector._CACHE["payload"]["storage"]["project"]
                self.assertEqual(proj_payload["scan_dirs"], [target_a, target_b])
                synced = proj_payload["user_scans"][target_a]
                self.assertFalse(synced["scanning"])
                self.assertTrue(synced["scanned"])
                self.assertTrue(synced["exists"])
                self.assertAlmostEqual(synced["used_gb"], 6.0, places=3)
                self.assertEqual([s["name"] for s in synced["subdirs"]], ["datasets", ".cache"])
                self.assertTrue(synced["scanned_at"])

                removed = collector.remove_project_scan_dir(target_a)
                self.assertTrue(removed["ok"])
                self.assertEqual(removed["scan_dirs"], [target_b])
                self.assertNotIn(target_a, removed["user_scans"])
        finally:
            collector._CACHE.update(saved_cache)
            collector._INIT_FS_CACHE.update(saved_init)
            collector._QUOTA_CACHE.update(saved_quota)
            collector._PROJECT_DU_CACHE.clear()
            collector._PROJECT_DU_CACHE.update(saved_proj)
            collector._PROJECT_DU_VER = saved_ver
            settings.CURRENT.project_scan_dirs = saved_dirs


class RemoteCommandTest(unittest.TestCase):
    def test_static_and_storage_queries_are_optional(self):
        lean = remote.build_probe_command(need_static=False, need_init_fs=False)
        quota_only = remote.build_probe_command(need_static=False, need_init_fs=False, need_quota=True)
        full = remote.build_probe_command(need_static=True, need_init_fs=True)
        self.assertNotIn("show partition", lean)
        self.assertNotIn("sacctmgr", lean)
        self.assertNotIn("__MADAR_ASSOC__", lean)
        self.assertNotIn("__MADAR_MYQOS__", lean)
        self.assertNotIn("__MADAR_STORAGE__", lean)
        self.assertNotIn("__MADAR_QUOTA__", lean)
        self.assertNotIn("__MADAR_STORAGE__", quota_only)
        self.assertIn("__MADAR_QUOTA__", quota_only)
        self.assertIn("show partition", full)
        self.assertIn('"%i|%j|%u|%P|%b|%M|%T|%N|%r|%Q|%a|%q|%l|%D|%C"', lean)
        self.assertIn("__MADAR_ASSOC__", full)
        self.assertIn("__MADAR_MYQOS__", full)
        self.assertIn("__MADAR_STORAGE__", full)
        self.assertIn("__MADAR_QUOTA__", full)
        self.assertTrue(full.endswith("; true"))

    def test_du_command_bounds_concurrency_and_marks_timeouts(self):
        self.assertNotIn("&)", remote.DU_COMMAND)
        self.assertIn(") &", remote.DU_COMMAND)
        self.assertIn("TIMEOUT", remote.DU_COMMAND)
        self.assertIn("wait;", remote.DU_COMMAND)

    def test_project_du_command_validates_and_quotes_path(self):
        cmd = remote.build_project_du_command("/dpc/kuex0095/100069958_ku/")
        self.assertNotIn("&)", cmd)
        self.assertIn(") &", cmd)
        self.assertIn("EXISTS|no", cmd)
        self.assertIn("EXISTS|unreadable", cmd)
        self.assertIn("EXISTS|yes", cmd)
        self.assertIn("USER_DIRS|", cmd)
        self.assertIn("TIMEOUT", cmd)
        self.assertIn("madar_p=/dpc/kuex0095/100069958_ku;", cmd)
        self.assertIn("-ge 6", cmd)
        self.assertTrue(cmd.endswith("; true"))

        spaced = remote.build_project_du_command("/dpc/kuex0095/my data")
        self.assertIn("madar_p='/dpc/kuex0095/my data';", spaced)

        for bad in ("", "/dpc", "/dpc/kuex0095", "/dpc/kuex0095/..", "/home/alice", "/dpc/kuex0095/a;id"):
            with self.assertRaises(ValueError):
                remote.build_project_du_command(bad)

    def test_split_sections(self):
        raw = "noise\n__MADAR_NODES__\nNodeName=a\n__MADAR_QOS__\nnormal|0|||\n\n__MADAR_QUOTA__\nUser Home disk usage: [] 10% (5.0G out of 50.0G)\n"
        sections = remote.split_sections(raw)
        self.assertEqual(sections["nodes"], ["NodeName=a"])
        self.assertEqual(sections["qos"], ["normal|0|||", ""])
        self.assertEqual(sections["quota"], ["User Home disk usage: [] 10% (5.0G out of 50.0G)"])
        self.assertEqual(sections["queue"], [])


if __name__ == "__main__":
    unittest.main()
