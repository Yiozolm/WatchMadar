"""Start and end notifications: what two sacct listings in a row lead to."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))

from watchmadar import job_events, slurm  # noqa: E402

EXIT_CODES = {"FAILED": "1:0", "OUT_OF_MEMORY": "0:125", "TIMEOUT": "0:15"}


def listing(*rows: str) -> list[dict]:
    """Jobs from short rows "id state [gpus]", via the format of the probe's sacct section."""
    lines = []
    for row in rows:
        job_id, state, gpus = [*row.split(), "0"][:3]
        ran = state != "PENDING" and "[" not in job_id
        tres = "cpu=8,mem=64G,node=1" + (f",gres/gpu={gpus}" if gpus != "0" else "")
        lines.append("|".join([
            job_id, state, EXIT_CODES.get(state, "0:0"), "00:10:00" if ran else "00:00:00", "8", tres, "",
            "node-1" if ran else "None assigned", "train",
        ]))
    return slurm.parse_recent_jobs([*lines, "SACCT|ok"])


class JobEventsTest(unittest.TestCase):
    def setUp(self):
        self.state = None

    def look(self, *rows: str, queue: tuple[str, ...] = (), unresolved: tuple[str, ...] = ()) -> list[str]:
        """One refresh. Returns the titles; the whole events are in ``self.events``."""
        squeue = [dict(zip(("id", "status"), row.split())) for row in queue]
        self.state, changes = job_events.compare(self.state, listing(*rows), squeue, set(unresolved))
        self.events = job_events.describe(changes)
        return [event["title_zh"] for event in self.events]

    def test_the_first_listing_is_only_the_baseline(self):
        self.assertEqual(self.look("1 FAILED", "2 COMPLETED", "3 RUNNING", "4_1 FAILED", "4_2 COMPLETED"), [])
        self.assertEqual(self.look("1 FAILED", "2 COMPLETED", "3 RUNNING", "4_1 FAILED", "4_2 COMPLETED"), [])

    def test_a_job_starts_and_ends(self):
        self.look("1 PENDING", "2 PENDING 4")
        self.assertEqual(self.look("1 RUNNING", "2 RUNNING 4"), ["▶ 任务已上机运行 · #1", "▶ 任务已上机运行 · #2"])
        self.assertEqual(self.events[0]["body_zh"], "train 已在 node-1 启动 (8 核)")  # a CPU job has no GPUs to show
        self.assertEqual(self.events[1]["body_zh"], "train 已在 node-1 启动 (4 GPU)")
        self.assertEqual(self.look("1 COMPLETED", "2 RUNNING 4"), ["✓ 任务已完成 · #1"])
        self.assertEqual(self.look("1 COMPLETED", "2 OUT_OF_MEMORY 4"), ["⚠ 任务内存溢出 (OOM) · #2"])
        self.assertEqual(self.events[0]["level"], "error")
        self.assertEqual(self.look("1 COMPLETED", "2 OUT_OF_MEMORY 4"), [])

    def test_every_way_to_end_has_its_own_words(self):
        ways = {
            "FAILED": ("⚠ 任务异常退出 (FAILED) · #7", "error"),
            "TIMEOUT": ("⏱ 任务达到墙钟时限 · #7", "warn"),
            "NODE_FAIL": ("⚠ 任务异常退出 (NODE_FAIL) · #7", "error"),
            "PREEMPTED": ("⚠ 任务异常退出 (PREEMPTED) · #7", "error"),
            "CANCELLED": ("任务已取消 · #7", "info"),
            "COMPLETED": ("✓ 任务已完成 · #7", "ok"),
        }
        for state, (title, level) in ways.items():
            with self.subTest(state=state):
                self.state = None
                self.look("7 RUNNING")
                self.assertEqual(self.look(f"7 {state}"), [title])
                self.assertEqual(self.events[0]["level"], level)

    def test_a_missing_job_is_looked_up_and_never_called_completed(self):
        self.look("1 RUNNING", "2 COMPLETED")
        jobs = listing("2 COMPLETED")
        self.assertEqual(job_events.to_look_up(self.state, jobs, []), ["1"])
        self.assertEqual(job_events.to_look_up(self.state, jobs, [{"id": "1", "status": "RUNNING"}]), [])
        self.assertEqual(self.look("2 COMPLETED"), [])

    def test_a_quick_job_is_reported_only_if_it_went_wrong(self):
        self.look("1 COMPLETED")
        self.assertEqual(self.look("1 COMPLETED", "2 COMPLETED", "3 FAILED", "4 RUNNING"), ["⚠ 任务异常退出 (FAILED) · #3"])
        self.assertEqual(self.look("5_1 COMPLETED", "5_2 COMPLETED", "6_1 COMPLETED", "6_2 FAILED"),
                         ["⚠ 数组任务已结束，1 个异常 · #6"])

    def test_an_array_gives_one_message_each_for_start_first_failure_and_end(self):
        self.look("9_[0-9%4] PENDING")
        self.assertEqual(self.look("9_0 RUNNING", "9_1 RUNNING", "9_[2-9%4] PENDING"), ["▶ 数组任务开始运行 · #9"])
        self.assertEqual(self.look("9_0 COMPLETED", "9_1 RUNNING", "9_2 RUNNING", "9_[3-9%4] PENDING"), [])
        self.assertEqual(self.look("9_0 COMPLETED", "9_1 FAILED", "9_2 RUNNING", "9_[3-9%4] PENDING"),
                         ["⚠ 数组任务出现异常 · #9"])
        self.assertIn("_1 (退出码 1:0)", self.events[0]["body_zh"])
        self.assertEqual(self.look("9_0 COMPLETED", "9_1 FAILED", "9_2 FAILED", "9_3 RUNNING", "9_[4-9%4] PENDING"), [])
        self.assertEqual(self.look("9_0 COMPLETED", "9_1 FAILED", "9_2 FAILED", "9_3 COMPLETED", "9_[4-9%4] CANCELLED"),
                         ["⚠ 数组任务已结束，2 个异常 · #9"])
        self.assertEqual(self.events[0]["body_zh"], "train：2 个完成、2 个异常、6 个取消。异常：_1 (退出码 1:0)、_2 (退出码 1:0)")
        self.assertEqual(self.look("9_0 COMPLETED", "9_1 FAILED", "9_2 FAILED", "9_3 COMPLETED", "9_[4-9%4] CANCELLED"), [])

    def test_many_at_once_share_one_message(self):
        ids = range(1, 16)
        self.look(*(f"{i} PENDING" for i in ids))
        self.assertEqual(self.look(*(f"{i} RUNNING" for i in ids)), ["▶ 15 个任务已上机运行"])
        self.assertEqual(self.look(*(f"{i} {'FAILED' if i > 13 else 'COMPLETED'}" for i in ids)), ["⚠ 15 个任务已结束，2 个异常"])
        self.assertEqual(self.events[0]["level"], "error")
        self.assertIn("train #14 (退出码 1:0)、train #15 (退出码 1:0)", self.events[0]["body_zh"])

        arrays = range(21, 25)
        self.look(*(f"{i}_[0-1] PENDING" for i in arrays))
        self.assertEqual(self.look(*(f"{i}_0 RUNNING" for i in arrays), *(f"{i}_1 PENDING" for i in arrays)),
                         ["▶ 4 个任务已上机运行"])
        self.assertEqual(self.look(*(f"{i}_0 FAILED" for i in arrays), *(f"{i}_1 RUNNING" for i in arrays)),
                         ["⚠ 4 个数组任务出现异常"])
        self.assertEqual(self.look(*(f"{i}_0 FAILED" for i in arrays), *(f"{i}_1 COMPLETED" for i in arrays)),
                         ["⚠ 8 个任务已结束，4 个异常"])

    def test_held_and_dependent_jobs_are_only_in_squeue(self):
        waiting = ("1 PENDING", "2_[0-3] PENDING")
        self.look(queue=waiting)
        self.assertEqual(self.look(queue=waiting), [])
        self.assertEqual(self.look("1 RUNNING", "2_0 RUNNING", queue=("1 RUNNING", "2_0 RUNNING", "2_[1-3] PENDING")),
                         ["▶ 任务已上机运行 · #1", "▶ 数组任务开始运行 · #2"])
        # The other tasks are held: sacct does not list them, but the array has not ended.
        self.assertEqual(self.look("1 RUNNING", "2_0 COMPLETED", queue=("1 RUNNING", "2_[1-3] PENDING")), [])
        # Once squeue has none left either, the array is looked up in full before the summary.
        self.assertEqual(job_events.to_look_up(self.state, listing("1 RUNNING", "2_0 COMPLETED"), []), ["2"])

    def test_a_start_is_not_lost_while_accounting_lags(self):
        self.look(queue=("1 PENDING", "2 PENDING"))
        # squeue already shows them running, sacct has no record yet.
        self.assertEqual(self.look(queue=("1 RUNNING", "2 RUNNING")), [])
        self.assertEqual(self.look("1 RUNNING", "2 COMPLETED", queue=("1 RUNNING",)),
                         ["▶ 任务已上机运行 · #1", "✓ 任务已完成 · #2"])

    def test_a_failed_look_up_only_holds_up_its_own_job(self):
        self.look("1 RUNNING", "2 RUNNING", "5_0 RUNNING", "5_1 COMPLETED")
        # 1 and the first task of 5 are older than the listing, and looking them up did not work.
        rows = ("2 FAILED", "5_1 COMPLETED")
        for expected in (["⚠ 任务异常退出 (FAILED) · #2"], []):
            self.assertEqual(job_events.to_look_up(self.state, listing(*rows), []), ["1", "5"])
            self.assertEqual(self.look(*rows, unresolved=("1", "5")), expected)
        self.assertEqual(self.look("1 COMPLETED", "2 FAILED", "5_0 FAILED", "5_1 COMPLETED"),
                         ["✓ 任务已完成 · #1", "⚠ 数组任务已结束，1 个异常 · #5"])

    def test_every_text_exists_in_both_languages(self):
        self.look("1 PENDING", "2 RUNNING", "3_[0-1] PENDING", "4_[0-1] PENDING", "5_0 RUNNING")
        self.look("1 RUNNING", "2 FAILED", "3_0 RUNNING", "3_1 PENDING", "4_0 FAILED", "4_1 PENDING", "5_0 COMPLETED")
        self.assertEqual(len(self.events), 5)
        for event in [*self.events, job_events.sacct_unavailable(10)]:
            for key in ("title_zh", "body_zh", "title_en", "body_en"):
                self.assertTrue(event[key].strip(), (event, key))
            self.assertTrue((event["title_en"] + event["body_en"]).replace("▶", "").replace("⚠", "").replace("✓", "").replace("·", "").isascii(), event)


if __name__ == "__main__":
    unittest.main()
