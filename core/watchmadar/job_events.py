"""Turn two listings of the user's own jobs into start and end notifications.

The probe lists every job the user had during the last day, on all partitions
(:func:`watchmadar.slurm.parse_recent_jobs`). Whatever changed since the
previous listing is news, including a job that started and failed between two
refreshes. What may have ended before that day, for example while the computer
was asleep, is looked up by id first (:func:`to_look_up`). A job has ended only
once sacct shows a final state for it, never because it is missing somewhere.

Whoever submits a job that starts at once does not need to be told, so a start
is reported only if the job was seen waiting before. Likewise a job that came
and went between two refreshes, typically a quick test, is reported only if it
went wrong.

A job array gives at most three messages: when its first task starts, when a
task fails for the first time, and a summary once no task is left. More than
``MAX_AT_ONCE`` messages of one kind in one refresh are merged into one.

``queue`` is squeue's list of the user's jobs. It is needed for jobs that are
held or wait for another job: sacct only lists those when asked for their id.

Pure functions; the collector keeps the state and delivers the events.
"""

from __future__ import annotations

ACTIVE_PHASES = {"pending", "running"}
BAD_PHASES = {"failed", "oom", "timeout", "node_fail", "preempted"}
MAX_AT_ONCE = 3
_MAX_NAMES = 4


def _no_changes() -> dict:
    return {"started": [], "ended": [], "array_started": {}, "array_failing": {}, "array_ended": {}}


def base_id(job_id: str) -> str:
    """``4815800`` for its array tasks ``4815800_7`` and ``4815800_[8-20]``, and for ``4815800+0``."""
    return job_id.partition("_")[0].partition("+")[0]


def to_look_up(previous: dict | None, jobs: list[dict], queue: list[dict]) -> list[str]:
    """Ids of the jobs and arrays that seem to have ended and need their complete record.

    The listing covers one day. A job that was waiting or running and is now in
    neither list ended before that, and so may have the first tasks of an array.
    """
    if previous is None:
        return []
    present = {base_id(job["id"]) for job in queue}
    present |= {base_id(job["id"]) for job in jobs if job["phase"] in ACTIVE_PHASES or not job["array"]}
    arrays = previous["arrays"]
    unfinished = {job["array"] for job in jobs if job["array"] and job["array"] not in arrays}
    unfinished |= {array_id for array_id, array in arrays.items() if array["open"]}
    unfinished |= {job_id for job_id, phase in previous["phases"].items() if "_" not in job_id and phase in ACTIVE_PHASES}
    return sorted(unfinished - present)


def compare(
    previous: dict | None, jobs: list[dict], queue: list[dict], unresolved: set[str] | frozenset[str] = frozenset()
) -> tuple[dict, dict]:
    """Return ``(state, changes)``: the state for the next call and what happened since ``previous``.

    Without a previous state everything counts as old and nothing is reported.
    ``unresolved`` are the ids from :func:`to_look_up` that sacct gave no answer
    for; they stay as they were and are looked up again next time.
    """
    phases_before = previous["phases"] if previous else {}
    arrays_before = previous["arrays"] if previous else {}
    unseen = {"open": True, "started": False, "failing": False}
    changes = _no_changes()
    queued_arrays = {base_id(job["id"]) for job in queue if "_" in job["id"]}
    arrays = {array_id: arrays_before[array_id] for array_id in unresolved if array_id in arrays_before}
    arrays.update({array_id: arrays_before.get(array_id, unseen) for array_id in queued_arrays})
    by_array: dict[str, list[dict]] = {}

    def just_ended(job: dict) -> bool:
        return job["phase"] not in ACTIVE_PHASES and phases_before.get(job["id"], "running") in ACTIVE_PHASES

    for job in jobs:
        if job["array"]:
            if job["array"] not in unresolved:
                by_array.setdefault(job["array"], []).append(job)
        elif just_ended(job):
            if job["id"] in phases_before or job["phase"] in BAD_PHASES:
                changes["ended"].append(job)
        elif job["phase"] == "running" and phases_before.get(job["id"]) == "pending":
            changes["started"].append(job)

    for array_id, tasks in by_array.items():
        before = arrays_before.get(array_id, unseen)
        is_open = array_id in queued_arrays or any(task["phase"] in ACTIVE_PHASES for task in tasks)
        begun = [task for task in tasks if task["phase"] == "running" or task["ran"]]
        failed = [task for task in tasks if task["phase"] in BAD_PHASES]
        newly_failed = any(just_ended(task) for task in failed)
        if not is_open:
            if before["open"] and (array_id in arrays_before or failed):
                changes["array_ended"][array_id] = tasks
        elif newly_failed and not before["failing"]:
            changes["array_failing"][array_id] = failed
        elif begun and array_id in arrays_before and not before["started"]:
            changes["array_started"][array_id] = begun
        arrays[array_id] = {
            "open": is_open,
            "started": before["started"] or bool(begun),
            "failing": before["failing"] or (previous is not None and newly_failed),
        }

    phases = {job_id: phases_before[job_id] for job_id in unresolved if job_id in phases_before}
    for job in queue:
        # A job that has just started may not be in sacct yet; it must not be forgotten for that.
        job_id = base_id(job["id"])
        phase = "pending" if job["status"] == "PENDING" else phases_before.get(job_id)
        if phase and "_" not in job["id"]:
            phases[job_id] = phase
    phases.update({job["id"]: job["phase"] for job in jobs})
    return {"phases": phases, "arrays": arrays}, changes if previous is not None else _no_changes()


def describe(changes: dict) -> list[dict]:
    """The notifications for ``changes``, in Chinese and English."""
    events = []
    started, arrays = changes["started"], changes["array_started"]
    if len(started) + len(arrays) > MAX_AT_ONCE:
        jobs = _with_tasks(started, arrays)
        events.append(_event(
            "job_started", "info", "",
            f"▶ {len(jobs)} 个任务已上机运行", _names(jobs, _id_label),
            f"▶ {len(jobs)} Jobs Started", _names(jobs, _id_label, en=True),
        ))
    else:
        events.extend(_single_started(job) for job in started)
        events.extend(_array_started(array_id, tasks) for array_id, tasks in arrays.items())

    ended, arrays = changes["ended"], changes["array_ended"]
    if len(ended) + len(arrays) > MAX_AT_ONCE:
        events.append(_summary(_with_tasks(ended, arrays)))
    else:
        events.extend(_single_ended(job) for job in ended)
        events.extend(_summary(tasks, array_id) for array_id, tasks in arrays.items())

    arrays = changes["array_failing"]
    if len(arrays) > MAX_AT_ONCE:
        tasks = _with_tasks([], arrays)
        events.append(_event(
            "job_finished", _level(tasks), "",
            f"⚠ {len(arrays)} 个数组任务出现异常",
            f"共 {len(tasks)} 个任务异常：{_names(tasks, _id_label)}；其余任务继续，全部结束后再汇总",
            f"⚠ {len(arrays)} Job Arrays Have Failures",
            f"{len(tasks)} task(s) failed: {_names(tasks, _id_label, en=True)}. "
            "The others continue; a summary follows when all have ended",
        ))
    else:
        events.extend(_array_failing(array_id, tasks) for array_id, tasks in arrays.items())
    return events


def _with_tasks(jobs: list[dict], arrays: dict[str, list[dict]]) -> list[dict]:
    return jobs + [task for tasks in arrays.values() for task in tasks]


def sacct_unavailable(misses: int) -> dict:
    """Without sacct there is no job news at all, so say that instead of staying silent."""
    return _event(
        "job_watch_paused", "warn", "",
        "⚠ 暂时查不到任务状态",
        f"登录节点上的 sacct 已连续 {misses} 次没有应答，任务上机 / 结束提醒会推迟到它恢复之后",
        "⚠ Job Status Unavailable",
        f"sacct on the login node has not answered {misses} times in a row; job notifications are delayed until it does",
    )


def _event(kind: str, level: str, job_id: str, title_zh: str, body_zh: str, title_en: str, body_en: str) -> dict:
    return {
        "kind": kind, "level": level, "job_id": job_id,
        "title_zh": title_zh, "body_zh": body_zh, "title_en": title_en, "body_en": body_en,
    }


def _level(jobs: list[dict]) -> str:
    phases = {job["phase"] for job in jobs}
    if phases & (BAD_PHASES - {"timeout"}):
        return "error"
    if "timeout" in phases:
        return "warn"
    return "ok" if phases == {"completed"} else "info"


def _reason(job: dict, en: bool) -> str:
    texts = {
        "oom": ("内存溢出", "out of memory"),
        "timeout": ("超时", "timed out"),
        "node_fail": ("节点故障", "node failure"),
        "preempted": ("被抢占", "preempted"),
        "failed": (f"退出码 {job['exit_code']}", f"exit code {job['exit_code']}"),
    }
    zh, english = texts.get(job["phase"], ("", ""))
    return english if en else zh


def _id_label(job: dict) -> str:
    return f"{job['name']} #{job['id']}"


def _task_label(job: dict) -> str:
    return "_" + job["id"].partition("_")[2]


def _names(jobs: list[dict], label, en: bool = False) -> str:
    """The first few jobs by name, failed ones with the reason."""
    items = []
    for job in jobs[:_MAX_NAMES]:
        reason = _reason(job, en)
        items.append(f"{label(job)} ({reason})" if reason else label(job))
    rest = len(jobs) - len(items)
    if en:
        return ", ".join(items) + (f" and {rest} more" if rest else "")
    return "、".join(items) + (f" 等 {len(jobs)} 个" if rest else "")


def _size(job: dict, cpu_unit: str) -> str:
    amounts = [f"{job[key]} {unit}" for key, unit in (("gpus", "GPU"), ("mig_slices", "MIG")) if job[key]]
    return " + ".join(amounts) or f"{job['cpus']} {cpu_unit}"


def _single_started(job: dict) -> dict:
    return _event(
        "job_started", "info", job["id"],
        f"▶ 任务已上机运行 · #{job['id']}",
        f"{job['name']} 已在 {job['node'] or '计算节点'} 启动 ({_size(job, '核')})",
        f"▶ Job Started · #{job['id']}",
        f"{job['name']} is now RUNNING on {job['node'] or 'a compute node'} ({_size(job, 'CPU')})",
    )


def _array_started(array_id: str, tasks: list[dict]) -> dict:
    name = tasks[0]["name"]
    return _event(
        "job_started", "info", array_id,
        f"▶ 数组任务开始运行 · #{array_id}",
        f"{name} 已有 {len(tasks)} 个任务上机，全部结束后再汇总通知",
        f"▶ Job Array Started · #{array_id}",
        f"{name}: {len(tasks)} task(s) started; a summary follows when all have ended",
    )


def _array_failing(array_id: str, tasks: list[dict]) -> dict:
    name = tasks[0]["name"]
    return _event(
        "job_finished", _level(tasks), array_id,
        f"⚠ 数组任务出现异常 · #{array_id}",
        f"{name} 已有 {len(tasks)} 个任务异常：{_names(tasks, _task_label)}；其余任务继续，全部结束后再汇总",
        f"⚠ Job Array Has Failures · #{array_id}",
        f"{name}: {len(tasks)} task(s) failed: {_names(tasks, _task_label, en=True)}. "
        "The others continue; a summary follows when all have ended",
    )


def _single_ended(job: dict) -> dict:
    job_id, name, elapsed = job["id"], job["name"], job["elapsed"]
    if job["phase"] == "oom":
        zh = en = ""
        if job["max_rss_gb"] and job["mem_gb"]:
            zh = f"峰值 {job['max_rss_gb']:.1f}/{round(job['mem_gb'])}G · "
            en = f"peak {job['max_rss_gb']:.1f}/{round(job['mem_gb'])}G · "
        texts = (
            f"⚠ 任务内存溢出 (OOM) · #{job_id}", f"{name} 因超出内存上限终止（{zh}耗时 {elapsed}）",
            f"⚠ Job OOM Killed · #{job_id}", f"{name} exceeded memory limit ({en}elapsed {elapsed})",
        )
    elif job["phase"] == "timeout":
        texts = (
            f"⏱ 任务达到墙钟时限 · #{job_id}", f"{name} 运行 {elapsed} 触达 --time 时限退出",
            f"⏱ Job Timed Out · #{job_id}", f"{name} reached walltime limit after {elapsed}",
        )
    elif job["phase"] in BAD_PHASES:
        texts = (
            f"⚠ 任务异常退出 ({job['state']}) · #{job_id}", f"{name} 退出码 {job['exit_code']} · 运行 {elapsed}",
            f"⚠ Job Failed ({job['state']}) · #{job_id}", f"{name} exited with {job['exit_code']} after {elapsed}",
        )
    elif job["phase"] == "completed":
        texts = (
            f"✓ 任务已完成 · #{job_id}", f"{name} 已运行结束（耗时 {elapsed}）",
            f"✓ Job Completed · #{job_id}", f"{name} finished (elapsed {elapsed})",
        )
    else:
        texts = (
            f"任务已取消 · #{job_id}", f"{name} 已取消（{f'运行 {elapsed}' if job['ran'] else '尚未上机'}）",
            f"Job Cancelled · #{job_id}", f"{name} was cancelled ({f'elapsed {elapsed}' if job['ran'] else 'never started'})",
        )
    return _event("job_finished", _level([job]), job_id, *texts)


def _summary(jobs: list[dict], array_id: str = "") -> dict:
    """One message for all tasks of an array, or for many jobs at once: the counts, and which ones failed."""
    label = _task_label if array_id else _id_label
    completed = sum(job["tasks"] for job in jobs if job["phase"] == "completed")
    cancelled = sum(job["tasks"] for job in jobs if job["phase"] == "cancelled")
    failed = [job for job in jobs if job["phase"] in BAD_PHASES]
    counts = ((completed, "完成", "completed"), (len(failed), "异常", "failed"), (cancelled, "取消", "cancelled"))
    body_zh = "、".join(f"{count} 个{zh}" for count, zh, _ in counts if count)
    body_en = ", ".join(f"{count} {en}" for count, _, en in counts if count)
    if failed:
        body_zh += f"。异常：{_names(failed, label)}"
        body_en += f". Failed: {_names(failed, label, en=True)}"
        mark, end_zh, end_en = "⚠ ", f"结束，{len(failed)} 个异常", f"Ended, {len(failed)} Failed"
    elif cancelled:
        mark, end_zh, end_en = "", "结束", "Ended"
    else:
        mark, end_zh, end_en = "✓ ", "全部完成", "Completed"
    if array_id:
        name = jobs[0]["name"]
        return _event(
            "job_finished", _level(jobs), array_id,
            f"{mark}数组任务已{end_zh} · #{array_id}", f"{name}：{body_zh}",
            f"{mark}Job Array {end_en} · #{array_id}", f"{name}: {body_en}",
        )
    if not failed:
        body_zh += f"：{_names(jobs, label)}"
        body_en += f": {_names(jobs, label, en=True)}"
    total = completed + len(failed) + cancelled
    return _event(
        "job_finished", _level(jobs), "",
        f"{mark}{total} 个任务已{end_zh}", body_zh, f"{mark}{total} Jobs {end_en}", body_en,
    )
