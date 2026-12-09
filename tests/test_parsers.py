"""Unit tests for the pure parsers, using the fake cluster's canned Slurm output."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))

from watchmadar import remote, slurm, storage  # noqa: E402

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
        self.assertEqual((gpu03["allocated"], gpu03["cpu_free"], gpu03["stranded_gpus"]), (4, 4, 4))

    def test_allocated_gpus_without_a_visible_job(self):
        # gpu-07's jobs run in a partition the dashboard does not list.
        owners = [gpu["process"] for gpu in self.gpus if gpu["node"] == "gpu-07" and gpu["status"] == "busy"]
        self.assertEqual(owners, ["Allocated by Slurm", "Allocated by Slurm"])

    def test_array_task_uses_the_base_job_priority(self):
        pending = next(job for job in self.jobs if job["id"] == "4815800_[2-6]")
        self.assertTrue(pending["prio_breakdown"]["in_sprio"])
        self.assertEqual(pending["prio_breakdown"]["age"], 950)
        self.assertFalse(pending["eligible"])  # JobArrayTaskLimit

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
        self.assertIsNone(storage.parse_df_line("too short", "/x"))

    def test_more_than_six_subdirs_fold_into_other(self):
        subdirs = [{"name": f"d{i}", "used_gb": 10 - i, "used_mb": (10 - i) * 1000, "share_pct": 10.0} for i in range(8)]
        paths = storage.build_user_paths(60.0, subdirs)
        self.assertEqual(len(paths), 6)
        self.assertEqual(paths[-1]["name"], "其他")


class RemoteCommandTest(unittest.TestCase):
    def test_static_and_storage_queries_are_optional(self):
        lean = remote.build_probe_command(need_static=False, need_init_fs=False)
        full = remote.build_probe_command(need_static=True, need_init_fs=True)
        self.assertNotIn("show partition", lean)
        self.assertNotIn("__MADAR_STORAGE__", lean)
        self.assertIn("show partition", full)
        self.assertIn("__MADAR_STORAGE__", full)
        self.assertTrue(full.endswith("; true"))

    def test_split_sections(self):
        raw = "noise\n__MADAR_NODES__\nNodeName=a\n__MADAR_QOS__\nnormal|0|||\n\n"
        sections = remote.split_sections(raw)
        self.assertEqual(sections["nodes"], ["NodeName=a"])
        self.assertEqual(sections["qos"], ["normal|0|||", ""])
        self.assertEqual(sections["queue"], [])


if __name__ == "__main__":
    unittest.main()
