"""Unit tests for the pure parsers, using the fake cluster's canned Slurm output."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))

from watchmadar import collector, history_db, remote, settings, slurm, storage  # noqa: E402

DATA = ROOT / "tests" / "fake_cluster" / "data"
_DB_PATCH = None


def setUpModule():
    global _DB_PATCH
    tmp = Path(tempfile.mkdtemp(prefix="wm-parsers-db-")) / "watchmadar.db"
    _DB_PATCH = mock.patch.dict(os.environ, {"MADAR_DB_FILE": str(tmp)})
    _DB_PATCH.start()
    history_db.close()


def tearDownModule():
    global _DB_PATCH
    history_db.close()
    if _DB_PATCH is not None:
        _DB_PATCH.stop()
        _DB_PATCH = None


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
        for value, cards, slices in (
            ("gres/gpu:nvidia_h200:3", 3, 0),
            ("gres/gpu:tesla_v100-sxm2-32gb:2", 2, 0),
            ("gres/gpu:nvidia_h200", 1, 0),
            ("gres/gpu:h200:4(IDX:0-1,3)", 4, 0),
            ("cpu=8,gres/gpu=2", 2, 0),
            ("gres/gpu:nvidia_h200_1g.18gb=3", 0, 3),
            ("N/A", 0, 0),
            ("gres/gpu:nvidia_h200_1g.18gb:2", 0, 2),
            ("gres/gpu:nvidia_h200_1g.18gb", 0, 1),
            ("gres/gpu:nvidia_h200:1,gres/gpu:nvidia_h200_1g.18gb:2", 1, 2),
        ):
            with self.subTest(value=value):
                self.assertEqual((slurm.gpu_request(value), slurm.mig_request(value)), (cards, slices))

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
        # No job in the queue output accounts for the GPUs allocated on gpu-07.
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


class MigNodeTest(unittest.TestCase):
    """One card of the node is cut into seven slices; Slurm's own totals count 14 GPUs."""

    NODE = (
        "NodeName=gpu-11 Gres=gpu:nvidia_h200:7(S:0-3),gpu:nvidia_h200_1g.18gb:7(S:0) RealMemory=2000000 AllocMem=0 "
        "State=MIXED Partitions=gpu "
        "CfgTRES=cpu=64,mem=1920G,billing=64,gres/gpu=14,gres/gpu:nvidia_h200=7,gres/gpu:nvidia_h200_1g.18gb=7 "
        "AllocTRES={alloc}"
    )
    QUEUE = (
        "1|train|me|gpu|gres/gpu:nvidia_h200:3|1:00|RUNNING|gpu-11|None|1|x|normal|1:00:00|1|24\n"
        "2|slices|me|gpu|gres/gpu:nvidia_h200_1g.18gb:2|1:00|RUNNING|gpu-11|None|1|x|normal|1:00:00|1|2\n"
    )

    def test_slices_are_not_counted_as_cards(self):
        nodes, gpus = slurm.parse_nodes(self.NODE.format(alloc=""), [])
        self.assertEqual((nodes[0]["total"], nodes[0]["allocated"], len(gpus)), (7, 0, 7))
        self.assertEqual(nodes[0]["gres_type"], "nvidia_h200")
        self.assertEqual(nodes[0]["mig"], [{"type": "nvidia_h200_1g.18gb", "profile": "1g.18gb", "total": 7, "allocated": 0}])
        self.assertEqual(nodes[0]["cpus_per_gpu"], 8)  # 64 cores for 8 cards, one of them sliced

    def test_slices_in_use_do_not_make_cards_busy(self):
        jobs = slurm.parse_jobs(self.QUEUE)
        self.assertEqual([(job["gpus"], job.get("mig_slices")) for job in jobs], [(3, None), (0, 2)])
        nodes, gpus = slurm.parse_nodes(
            self.NODE.format(alloc="cpu=26,mem=300G,gres/gpu=5,gres/gpu:nvidia_h200=3,gres/gpu:nvidia_h200_1g.18gb=2"), jobs
        )
        self.assertEqual((nodes[0]["total"], nodes[0]["allocated"], nodes[0]["mig"][0]["allocated"]), (7, 3, 2))
        self.assertEqual([gpu["job_id"] for gpu in gpus if gpu["job_id"]], ["1", "1", "1"])

    def test_slices_of_past_jobs_are_not_counted_as_cards(self):
        tres = "billing=2,cpu=2,gres/gpu:nvidia_h200_1g.18gb=2,gres/gpu=2,mem=8G,node=1"
        recent = slurm.parse_recent_jobs([f"1|RUNNING|0:0|10:00:00|2|{tres}||gpu-11|slices", "SACCT|ok"])
        self.assertEqual((recent[0]["gpus"], recent[0]["mig_slices"]), (0, 2))
        row = f"1|slices|acc|gpu|normal|COMPLETED|0:0|10:00:00|36000|1-00:00:00|8G|2|1|{tres}||01:00:00|2026-12-01T00:00:00|2026-12-01T10:00:00|gpu-11|/w"
        history = slurm.parse_sacct_history("__MADAR_SACCT__\n" + row, include_active=False)
        self.assertEqual((history["jobs"][0]["gpus"], history["jobs"][0]["mig_slices"], history["jobs"][0]["gpu_hours"]), (0, 2, 0.0))

    def test_ordinary_nodes_have_no_slices(self):
        nodes, _ = slurm.parse_nodes("NodeName=gpu-14 Gres=gpu:nvidia_l40s:1(S:0) State=IDLE CfgTRES=cpu=64,mem=500G,gres/gpu=1", [])
        self.assertEqual((nodes[0]["total"], nodes[0]["gres_type"], nodes[0]["mig"]), (1, "nvidia_l40s", []))


class CpuQueueTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.partitions = slurm.parse_partitions(fixture("partitions.txt"))
        cls.node_partitions = slurm.parse_node_partitions(fixture("nodes.txt"))
        cls.sprio = slurm.parse_sprio(fixture("sprio.txt") + fixture("sprio_cpu.txt"))
        cls.all_jobs = slurm.parse_jobs(fixture("squeue.txt") + fixture("squeue_cpu.txt"), sprio_map=cls.sprio)

    def test_partition_kind_comes_from_its_nodes(self):
        kinds = {name: part["kind"] for name, part in self.node_partitions.items()}
        self.assertEqual(kinds, {"cpu": "cpu", "gpu": "gpu", "interactive": "gpu", "gpu-admin": "gpu"})

    def test_cpu_partition_totals(self):
        cpu = self.node_partitions["cpu"]
        self.assertEqual(
            (cpu["nodes_total"], cpu["nodes_full"], cpu["nodes_mixed"], cpu["nodes_idle"], cpu["nodes_unavailable"]),
            (4, 1, 1, 1, 1),
        )
        # The 96 free cores of the draining cpu-04 are unavailable, its 32 busy ones still allocated.
        self.assertEqual(
            (cpu["cpu_total"], cpu["cpu_allocated"], cpu["cpu_idle"], cpu["cpu_unavailable"]),
            (512, 256, 160, 96),
        )
        self.assertEqual([node["name"] for node in cpu["unavailable_nodes"]], ["cpu-04"])
        self.assertEqual(cpu["unavailable_nodes"][0]["reason"], "Memory errors on DIMM 3")

    def test_jobs_are_split_by_partition(self):
        gpu_jobs, cpu_jobs = slurm.split_jobs_by_kind(self.all_jobs, self.node_partitions)
        self.assertEqual({job["partition"] for job in cpu_jobs}, {"cpu"})
        self.assertEqual({job["partition"] for job in gpu_jobs}, {"gpu", "interactive"})
        # A CPU-only request inside a GPU partition still belongs to the GPU queue.
        self.assertIn("4815960", [job["id"] for job in gpu_jobs])

    def test_multi_partition_and_unknown_partition_jobs(self):
        jobs = slurm.parse_jobs(
            "1|a|u|cpu,gpu|N/A|0:00|PENDING||Priority|1|x|normal|1:00|1|4\n"
            "2|b|u|gone|N/A|0:00|PENDING||Priority|1|x|normal|1:00|1|4\n"
            "3|c|u|gone|gres/gpu:1|0:00|PENDING||Priority|1|x|normal|1:00|1|4\n"
        )
        gpu_jobs, cpu_jobs = slurm.split_jobs_by_kind(jobs, self.node_partitions)
        self.assertEqual([job["id"] for job in gpu_jobs], ["1", "3"])
        self.assertEqual([job["id"] for job in cpu_jobs], ["2"])

    def test_cpu_payload_counts_and_limits(self):
        _, cpu_jobs = slurm.split_jobs_by_kind(self.all_jobs, self.node_partitions)
        slurm.tag_job_ownership(cpu_jobs, "100012345", {"kuex0095"}, {"100012345", "100012346"})
        payload = slurm.build_cpu_payload(cpu_jobs, self.node_partitions, self.partitions, list_limit=1)
        self.assertEqual(
            payload["summary"],
            {"total_jobs": 6, "running_jobs": 3, "running_cpus": 256, "pending_jobs": 3, "pending_cpus": 100},
        )
        # pending_cpus: 64 + 16 cores x 2 tasks (the array is throttled with %2) + 4.
        # Per state: the first job, plus every own/group job; the counts above still cover all six.
        self.assertEqual([job["id"] for job in payload["jobs"]], ["4816001", "4816002", "4816003", "4816010", "4816011_[1-10%2]"])
        self.assertEqual([part["name"] for part in payload["partitions"]], ["cpu"])
        part = payload["partitions"][0]
        self.assertEqual((part["max_time"], part["running_jobs"], part["pending_jobs"], part["pending_cpus"]), ("5-00:00:00", 3, 3, 100))

    def test_ownership_tags(self):
        jobs = slurm.parse_jobs(fixture("squeue_cpu.txt"))
        slurm.tag_job_ownership(jobs, "100012345", {"kuex0095"}, set())
        tags = {job["id"]: (job["is_mine"], job["is_group"], job["is_teammate"]) for job in jobs}
        self.assertEqual(tags["4816002"], (True, True, False))
        self.assertEqual(tags["4816003"], (False, True, True))
        self.assertEqual(tags["4816001"], (False, False, False))
        slurm.tag_job_ownership(jobs, "", set(), set())
        self.assertFalse(any(job["is_mine"] or job["is_group"] for job in jobs))

    def test_nice_is_part_of_the_priority_breakdown(self):
        by_id = {job["id"]: job for job in self.all_jobs}
        job = by_id["4816010"]
        breakdown = job["prio_breakdown"]
        self.assertEqual(breakdown["nice"], 900)
        self.assertEqual(
            breakdown["fairshare"] + breakdown["partition"] + breakdown["age"] - breakdown["nice"], job["priority"]
        )
        self.assertNotIn("nice", by_id["4816011_[1-10%2]"]["prio_breakdown"])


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
        # No partition filter: CPU partitions are part of the queue, whatever their names.
        self.assertNotIn(" -p ", lean)
        self.assertIn("__MADAR_ASSOC__", full)
        self.assertIn("__MADAR_MYQOS__", full)
        self.assertIn("__MADAR_STORAGE__", full)
        self.assertIn("__MADAR_QUOTA__", full)
        self.assertTrue(full.endswith("; true"))
        # The own jobs are only listed for the notifications.
        self.assertNotIn("sacct ", full)
        recent = remote.build_probe_command(need_static=False, need_init_fs=False, need_recent_jobs=True)
        self.assertIn('sacct -u "$madar_u" -S now-1days -n -P', recent)
        self.assertIn("__MADAR_RECENT__", recent)

    def test_own_jobs_command_only_takes_plain_ids(self):
        self.assertIn('sacct -u "$madar_u" -j 4814820,4815800 -n -P', remote.build_own_jobs_command(["4814820", "4815800"]))
        for bad in ([], [""], ["4815800_[2-6]"], ["1;id"], ["1", "$(id)"]):
            with self.subTest(ids=bad), self.assertRaises(ValueError):
                remote.build_own_jobs_command(bad)

    @unittest.skipIf(os.name == "nt", "the fake cluster's command stubs are bash scripts")
    def test_own_jobs_listing_runs_in_a_plain_shell(self):
        env = {**os.environ, "PATH": f"{DATA.parent / 'bin'}{os.pathsep}{os.environ['PATH']}", "FAKE_CLUSTER_DATA": str(DATA)}
        run = subprocess.run(
            ["sh", "-c", remote.build_own_jobs_command(["4814820", "4815160"])],
            env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual((run.returncode, run.stderr), (0, ""))
        jobs = {job["id"]: job for job in slurm.parse_recent_jobs(run.stdout.splitlines())}
        self.assertEqual({job_id: job["phase"] for job_id, job in jobs.items()}, {"4815160": "running", "4814820": "oom"})
        self.assertEqual((jobs["4814820"]["max_rss_gb"], jobs["4814820"]["mem_gb"]), (127.8, 128.0))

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

    def test_history_and_inspect_commands_validate_inputs(self):
        hist_cmd = remote.build_sacct_history_command(days=7)
        self.assertIn('sacct -u "$madar_u" -S "now-7days" -n -P', hist_cmd)
        self.assertIn("__MADAR_SACCT__", hist_cmd)
        self.assertTrue(hist_cmd.endswith("true"))
        self.assertIn('now-30days', remote.build_sacct_history_command(days=999))

        insp_cmd = remote.build_job_inspect_command("4815800_1", max_bytes=32768)
        self.assertIn("madar_jid=4815800_1;", insp_cmd)
        self.assertIn("__MADAR_JMETA__", insp_cmd)
        self.assertIn("__MADAR_STDOUT__", insp_cmd)
        self.assertIn("tail -c 32768", insp_cmd)
        self.assertTrue(insp_cmd.endswith("; true"))

        for bad_id in ("", "4815800_[2-6]", "123;id", "../123", "abc", "-5"):
            with self.assertRaises(ValueError):
                remote.build_job_inspect_command(bad_id)


class RecentJobsTest(unittest.TestCase):
    def test_no_answer_is_not_the_same_as_no_jobs(self):
        self.assertIsNone(slurm.parse_recent_jobs([]))
        self.assertIsNone(slurm.parse_recent_jobs(["10|RUNNING|0:0|00:10:00|8|cpu=8||node-1|train"]))
        self.assertEqual(slurm.parse_recent_jobs(["SACCT|ok"]), [])

    def test_rows(self):
        jobs = slurm.parse_recent_jobs([
            "10|CANCELLED by 1000|0:0|00:00:00|0|||None assigned|a|b",
            "11|FAILED|1:0|01:00:00|16|cpu=16,mem=128G,node=2,gres/gpu=4||node-[1-2]|train",
            "11.batch|OUT_OF_MEMORY|0:125|01:00:00|8|cpu=8,mem=64G,node=1|66060288K|node-1|batch",
            "12_[0-9,20%4]|PENDING|0:0|00:00:00|8|||None assigned|sweep",
            "12_10|RUNNING|0:0|00:05:00|8|cpu=8,mem=16G,node=1||node-3|sweep",
            "13+0|COMPLETED|0:0|00:05:00|8|cpu=8,mem=16G,node=1||node-3|het",
            "13+1|COMPLETED|0:0|00:05:00|8|cpu=8,mem=16G,node=1||node-4|het",
            "too|short",
            "SACCT|ok",
        ])
        self.assertEqual([(job["id"], job["array"], job["phase"], job["tasks"]) for job in jobs], [
            ("10", "", "cancelled", 1),
            ("11", "", "oom", 1),  # the job says FAILED, its step says why
            ("12_[0-9,20%4]", "12", "pending", 11),
            ("12_10", "12", "running", 1),
            ("13", "", "completed", 1),
        ])
        self.assertEqual((jobs[0]["name"], jobs[0]["node"], jobs[0]["ran"]), ("a|b", "", False))
        self.assertEqual((jobs[1]["gpus"], jobs[1]["mem_gb"], jobs[1]["max_rss_gb"]), (4, 64.0, 63.0))


class JobHistoryAndInspectTest(unittest.TestCase):
    def test_job_id_and_memory_cpu_helpers(self):
        self.assertTrue(slurm.is_valid_job_id("4815160"))
        self.assertTrue(slurm.is_valid_job_id("4815800_12"))
        self.assertFalse(slurm.is_valid_job_id("4815800_[2-6]"))
        self.assertFalse(slurm.is_valid_job_id("4815160.batch"))
        self.assertFalse(slurm.is_valid_job_id("123;rm"))

        self.assertEqual(slurm.parse_slurm_mem_bytes("0"), 0)
        self.assertEqual(slurm.parse_slurm_mem_bytes("1024K"), 1024 * 1024)
        self.assertEqual(slurm.parse_slurm_mem_bytes("256G"), 256 * (1024 ** 3))
        self.assertIsNone(slurm.parse_slurm_mem_bytes(""))
        self.assertIsNone(slurm.parse_slurm_mem_bytes("N/A"))

        self.assertEqual(slurm.parse_req_mem_bytes("4096Mc", alloc_cpus=8, alloc_nodes=1), 32 * (1024 ** 3))
        self.assertEqual(slurm.parse_req_mem_bytes("128Gn", alloc_cpus=16, alloc_nodes=2), 256 * (1024 ** 3))
        self.assertEqual(slurm.parse_total_cpu_seconds("04:12.500"), 252.5)
        self.assertEqual(slurm.parse_total_cpu_seconds("1-02:03:04"), 86400 + 2 * 3600 + 3 * 60 + 4)

    def test_sacct_history_aggregates_steps_and_diagnoses(self):
        raw = "USER|100012345\n__MADAR_SACCT__\n" + fixture("sacct.txt")
        parsed = slurm.parse_sacct_history(raw, include_active=False)
        self.assertEqual(parsed["user"], "100012345")
        # Running job 4815160 is excluded from finished history by default
        ids = [j["id"] for j in parsed["jobs"]]
        self.assertEqual(ids, ["4814820", "4814510", "4814105", "4813990"])

        by_id = {j["id"]: j for j in parsed["jobs"]}
        self.assertEqual(by_id["4814820"]["diagnosis"], "oom")
        self.assertAlmostEqual(by_id["4814820"]["max_rss_gb"], 127.75, places=2)
        self.assertEqual(by_id["4814510"]["diagnosis"], "over_mem")
        self.assertLess(by_id["4814510"]["mem_efficiency_pct"], 10.0)
        self.assertEqual(by_id["4814105"]["diagnosis"], "timeout")
        self.assertEqual(by_id["4813990"]["diagnosis"], "healthy")
        self.assertGreater(by_id["4813990"]["mem_efficiency_pct"], 65.0)

        summary = parsed["summary"]
        self.assertEqual(summary["total_jobs"], 4)
        self.assertEqual(summary["completed_jobs"], 2)
        self.assertEqual(summary["failed_jobs"], 2)
        self.assertEqual(summary["oom_jobs"], 1)
        self.assertEqual(summary["timeout_jobs"], 1)
        self.assertEqual(summary["inefficient_jobs"], 1)

        with_active = slurm.parse_sacct_history(raw, include_active=True)
        self.assertEqual(len(with_active["jobs"]), 5)

    def test_multinode_max_rss_compares_against_per_node_ram(self):
        rows = (
            "5000100|ddp-2node|kuex0095|gpu|normal|COMPLETED|0:0|02:00:00|7200|12:00:00|512G|32|2|"
            "cpu=32,gres/gpu:h200=8,gres/gpu=8,mem=512G,node=2||2-00:00:00|2026-12-20T01:00:00|2026-12-20T03:00:00|gpu-[01-02]|/home/u\n"
            "5000100.0|python|kuex0095|||COMPLETED|0:0|02:00:00|7200||512G|32|2|cpu=32,mem=512G,node=2|201326592K|2-00:00:00|2026-12-20T01:00:00|2026-12-20T03:00:00|gpu-[01-02]|\n"
        )
        parsed = slurm.parse_sacct_history(rows)
        job = parsed["jobs"][0]
        self.assertEqual(job["alloc_mem_gb"], 512.0)
        self.assertEqual(job["node_alloc_mem_gb"], 256.0)
        self.assertEqual(job["max_rss_gb"], 192.0)
        self.assertEqual(job["mem_efficiency_pct"], 75.0)
        self.assertEqual(job["diagnosis"], "healthy")

    def test_terminal_log_folds_carriage_returns_and_strips_ansi(self):
        raw_log = (
            "\x1b[32m[INFO]\x1b[0m Starting training\r\n"
            "Epoch 1:  10%|#         | 10/100\rEpoch 1:  50%|#####     | 50/100\rEpoch 1: 100%|##########| 100/100\r\n"
            "loss=0.412"
        )
        norm = slurm.normalize_terminal_log(raw_log, max_lines=50)
        self.assertEqual(
            norm["text"].splitlines(),
            ["[INFO] Starting training", "Epoch 1: 100%|##########| 100/100", "loss=0.412"],
        )
        self.assertFalse(norm["truncated_lines"])

        many = "\n".join(f"line-{i}" for i in range(40))
        capped = slurm.normalize_terminal_log(many, max_lines=10)
        self.assertTrue(capped["truncated_lines"])
        self.assertEqual(capped["lines"], 10)
        self.assertEqual(capped["text"].splitlines()[0], "line-30")

    def test_expand_slurm_path_and_parse_inspect(self):
        expanded = slurm.expand_slurm_path_pattern(
            "/home/%u/logs/%x-%A_%a-%j-%N.out",
            job_id="4815800_3",
            user="alice",
            job_name="sweep",
            node="gpu-[02-03]",
        )
        self.assertEqual(expanded, "/home/alice/logs/sweep-4815800_3-4815800_3-gpu-02.out")

        forbidden = remote.split_inspect_sections("__MADAR_JMETA__\nUSER|100012345\nFORBIDDEN|yes\n")
        res_forbid = slurm.parse_job_inspect(forbidden, "4815201")
        self.assertFalse(res_forbid["ok"])
        self.assertEqual(res_forbid["error_kind"], "forbidden")

        raw_ok = (
            "__MADAR_JMETA__\nUSER|100012345\nFORBIDDEN|no\n"
            "__MADAR_SCONTROL__\n"
            + fixture("jobs_scontrol.txt").splitlines()[0].replace("__FAKE_HOME__", "/home/100012345")
            + "\n__MADAR_SACCT__\n"
            + fixture("sacct.txt").splitlines()[0].replace("__FAKE_HOME__", "/home/100012345")
            + "\n__MADAR_STDOUT_META__\nPATH|/home/100012345/outputs/slurm-4815160.out\nEXISTS|yes\nSIZE|240\n"
            "__MADAR_STDOUT__\nstep 1\rstep 2\ndone\n__MADAR_END_STDOUT__\n"
            "__MADAR_STDERR_META__\nPATH|/home/100012345/outputs/slurm-4815160.out\nMERGED|yes\n"
        )
        parsed_ok = slurm.parse_job_inspect(remote.split_inspect_sections(raw_ok), "4815160")
        self.assertTrue(parsed_ok["ok"])
        self.assertEqual(parsed_ok["job"]["name"], "llama-ft-lora")
        self.assertEqual(parsed_ok["job"]["gpus"], 2)
        self.assertEqual(parsed_ok["job"]["cpus"], 16)
        self.assertTrue(parsed_ok["stdout"]["exists"])
        self.assertEqual(parsed_ok["stdout"]["text"], "step 2\ndone")
        self.assertTrue(parsed_ok["stderr"]["merged"])

    @unittest.skipIf(os.name == "nt", "the fake cluster's command stubs are bash scripts")
    def test_inspecting_an_ended_task_of_an_unfinished_array(self):
        """scontrol says "Job 70_1 not found" on stdout then; that is not another user's job."""
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp, "data")
            shutil.copytree(DATA, data)
            Path(tmp, "slurm-70_1.out").write_text("epoch 3\n", encoding="utf-8")
            with open(data / "sacct.txt", "a", encoding="utf-8", newline="\n") as rows:
                rows.write(
                    "70_1|sweep|kuex0095|gpu|normal|FAILED|1:0|00:10:00|600|01:00:00|64G|8|1|cpu=8,mem=64G,node=1,gres/gpu=1"
                    f"|1G|00:20:00|2026-12-20T08:00:00|2026-12-20T08:10:00|gpu-01|{tmp}\n"
                )
            with open(data / "jobs_scontrol.txt", "a", encoding="utf-8", newline="\n") as records:
                for job_id, array_id, user in ((72, 70, 100012345), (82, 80, 100023456)):
                    records.write(f"JobId={job_id} ArrayJobId={array_id} ArrayTaskId=2 JobName=sweep UserId={user}({user}) JobState=RUNNING\n")
            env = {**os.environ, "PATH": f"{DATA.parent / 'bin'}{os.pathsep}{os.environ['PATH']}", "FAKE_CLUSTER_DATA": str(data)}

            def inspect(job_id: str) -> dict:
                run = subprocess.run(
                    ["sh", "-c", remote.build_job_inspect_command(job_id)], env=env, capture_output=True, text=True, timeout=30
                )
                return slurm.parse_job_inspect(remote.split_inspect_sections(run.stdout), job_id)

            ended = inspect("70_1")
            self.assertTrue(ended["ok"], ended)
            self.assertEqual((ended["job"]["state"], ended["stdout"]["text"]), ("FAILED", "epoch 3"))
            self.assertEqual(inspect("70_2")["job"]["state"], "RUNNING")
            # Other users' jobs stay closed, whether scontrol still knows them or not.
            self.assertEqual(inspect("4815201")["error_kind"], "forbidden")
            self.assertEqual(inspect("80_2")["error_kind"], "forbidden")
            self.assertEqual(inspect("80_1")["error_kind"], "not_found")

    def test_collector_history_cache_and_inspect_validation(self):
        collector._HISTORY_CACHE.clear()
        fake_raw = "USER|100012345\n__MADAR_SACCT__\n" + fixture("sacct.txt")
        with mock.patch.object(collector, "run_remote", return_value=fake_raw) as run_mock:
            first = collector.load_job_history(days=7, force=False)
            second = collector.load_job_history(days=7, force=False)
            self.assertTrue(first["ok"])
            self.assertEqual(len(first["jobs"]), 4)
            self.assertEqual(first, second)
            run_mock.assert_called_once()

        bad_insp = collector.inspect_user_job("4815800_[2-6]")
        self.assertFalse(bad_insp["ok"])
        self.assertEqual(bad_insp["error_kind"], "invalid")


class NotificationTest(unittest.TestCase):
    """What the collector makes of a probe; the comparison itself is in test_job_events.py."""

    def setUp(self):
        for target, attribute, value in (
            (collector, "_WATCH_STATE", collector._new_watch_state()),
            (settings.CURRENT, "notify_jobs", True),
            (settings.CURRENT, "notify_gpu_idle_min", 0),
            (settings.CURRENT, "notify_quota", False),
        ):
            patch = mock.patch.object(target, attribute, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(collector._RECENT_EVENTS.clear)

    def look(self, *rows: str, jobs=(), cpu_jobs=(), remote_answer=None, **payload):
        """Evaluate one probe. ``rows`` are "id|state|exit code"; None instead of rows: sacct did not answer."""
        listed = None if rows == (None,) else self.listing(*rows)
        snapshot = {
            "cluster": {"connected": True, "gpu_idle": 0, "gpu_stranded": 0}, "nodes": [], "storage": {"user": "me"},
            "jobs": list(jobs), "cpu": {"jobs": list(cpu_jobs)}, **payload,
        }
        with mock.patch.object(collector, "run_remote", side_effect=[remote_answer]) as self.run_mock:
            return collector._evaluate_notification_events(snapshot, listed)

    @staticmethod
    def lines(*rows: str) -> list[str]:
        full = [row.split("|") for row in rows]
        return [f"{i}|{state}|{code}|01:00:00|8|cpu=8,mem=64G,node=1||node-1|train" for i, state, code in full] + ["SACCT|ok"]

    def listing(self, *rows: str) -> list[dict]:
        return slurm.parse_recent_jobs(self.lines(*rows))

    def test_job_gpu_and_quota_events_of_one_probe(self):
        settings.CURRENT.notify_gpu_idle_min = 2
        settings.CURRENT.notify_quota = True
        self.assertEqual(self.look(
            "4815900|PENDING|0:0", "4814820|RUNNING|0:0",
            cluster={"connected": True, "gpu_idle": 1, "gpu_stranded": 0},
            storage={"user": "me", "home_used_gb": 30.0, "home_quota_gb": 50.0},
        ), [])
        emitted = self.look(
            "4815900|RUNNING|0:0", "4814820|OUT_OF_MEMORY|0:125",
            cluster={"connected": True, "gpu_idle": 4, "gpu_stranded": 1},
            nodes=[{"name": "gpu-01", "mode": "normal", "total": 8, "allocated": 4, "stranded_gpus": 1}],
            storage={
                "user": "me", "home_used_gb": 46.5, "home_quota_gb": 50.0,
                "project": {"quotas": [{"name": "kuex0095", "used_tb": 1.72, "quota_tb": 2.0, "over_soft": True}]},
            },
        )
        self.assertEqual([event["kind"] for event in emitted],
                         ["job_started", "job_finished", "gpu_available", "quota_alert", "quota_alert"])
        self.assertIn("node-1", emitted[0]["body_zh"])
        self.assertEqual(emitted[1]["level"], "error")
        self.assertIn("OOM", emitted[1]["title_zh"])
        self.assertIn("gpu-01×3", emitted[2]["body_zh"])
        self.assertIn("93.0%", emitted[3]["body_zh"])
        self.assertIn("/dpc/kuex0095", emitted[4]["body_zh"])
        self.assertEqual(list(collector._RECENT_EVENTS)[-5:], emitted)
        self.run_mock.assert_not_called()

    def test_a_job_that_left_the_listing_is_looked_up(self):
        """After a weekend asleep, what ended on Saturday is older than the one-day listing."""
        self.look("1|RUNNING|0:0", "2|RUNNING|0:0")
        found = "\n".join(["USER|me", *self.lines("1|FAILED|1:0")])
        emitted = self.look("2|RUNNING|0:0", remote_answer=found)
        self.assertIn(" -j 1 ", self.run_mock.call_args.args[0])
        self.assertEqual([event["title_zh"] for event in emitted], ["⚠ 任务异常退出 (FAILED) · #1"])
        self.assertEqual(self.look("2|RUNNING|0:0"), [])
        self.run_mock.assert_not_called()

    def test_an_array_summary_counts_tasks_older_than_the_listing(self):
        self.look("5_1|COMPLETED|0:0", "5_2|RUNNING|0:0")
        everything = "\n".join(self.lines("5_0|FAILED|2:0", "5_1|COMPLETED|0:0", "5_2|COMPLETED|0:0"))
        emitted = self.look("5_2|COMPLETED|0:0", remote_answer=everything)
        self.assertEqual([event["body_zh"] for event in emitted], ["train：2 个完成、1 个异常。异常：_0 (退出码 2:0)"])

    def test_news_waits_while_sacct_does_not_answer(self):
        self.look("1|RUNNING|0:0")
        for _ in range(3):
            self.assertEqual(self.look(None), [])
        # The listing came back, but not the look-up of the job that is missing in it.
        self.assertEqual(self.look(remote_answer="USER|me\n"), [])
        emitted = self.look("2|FAILED|1:0", remote_answer=RuntimeError("SSH command failed"))
        self.assertEqual([event["title_zh"] for event in emitted], ["⚠ 任务异常退出 (FAILED) · #2"])
        emitted = self.look("1|TIMEOUT|0:15", "2|FAILED|1:0")
        self.assertEqual([event["title_zh"] for event in emitted], ["⏱ 任务达到墙钟时限 · #1"])

    def test_a_long_silence_of_sacct_is_reported_once(self):
        self.look("1|RUNNING|0:0")
        kinds = [event["kind"] for _ in range(25) for event in self.look(None)]
        self.assertEqual(kinds, ["job_watch_paused"])

    def test_switching_the_notifications_on_again_reports_nothing_old(self):
        self.look("1|RUNNING|0:0")
        settings.CURRENT.notify_jobs = False
        self.assertEqual(self.look(None), [])
        settings.CURRENT.notify_jobs = True
        self.assertEqual(self.look("1|FAILED|1:0", "2|RUNNING|0:0"), [])
        self.assertEqual(len(self.look("1|FAILED|1:0", "2|FAILED|1:0")), 1)

    def test_waiting_jobs_come_from_both_queues_but_only_own_ones(self):
        def waiting(job_id, mine=True):
            return {"id": job_id, "status": "PENDING", "is_mine": mine}

        self.look(jobs=[waiting("1"), waiting("3", mine=False)], cpu_jobs=[waiting("2")])
        emitted = self.look("1|RUNNING|0:0", "2|RUNNING|0:0", "3|RUNNING|0:0")
        self.assertEqual([event["job_id"] for event in emitted], ["1", "2"])


if __name__ == "__main__":
    unittest.main()
