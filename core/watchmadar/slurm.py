"""Parse Slurm command output into the dashboard's JSON structures.

Everything here is a pure function of the text Slurm printed: no SSH, no
caches, no clock. That keeps the parsers easy to test against the fixtures in
``tests/fake_cluster/data`` and gives any future port (for example a Rust
collector for the mobile app) a precise reference to match.
"""

from __future__ import annotations

import re


_KV_RE = re.compile(r"([A-Za-z][A-Za-z0-9_]*)=(.*?)(?=\s+[A-Za-z][A-Za-z0-9_]*=|$)")
_TRES_GPU_RE = re.compile(r"(?:^|,)gres/gpu=(\d+)")
_TRES_CPU_RE = re.compile(r"(?:^|,)cpu=(\d+)")
_TRES_MEM_RE = re.compile(r"(?:^|,)mem=(\d+(?:\.\d+)?)([KMGTP]?)")
_TRES_TYPED_GPU_RE = re.compile(r"(?:^|,)gres/gpu:([^=,]+)=(\d+)")
# Type of a MIG slice, e.g. "nvidia_h200_1g.18gb"; the digit is the slice's share in sevenths of a card.
_MIG_TYPE_RE = re.compile(r"(?:^|[_-])((\d)g\.\d+gb\S*)$")
_REASON_BRACKET_RE = re.compile(r"\s*\[[^\]]*\]\s*$")
_NODELIST_BRACKET_RE = re.compile(r"^([^\[\]]*)\[([0-9,\-]+)\](.*)$")
_ARRAY_SPEC_RE = re.compile(r"_\[([0-9,\-:]+)(?:%(\d+))?\]$")
_BLOCKED_REASON_PREFIX_RE = re.compile(r"^(?:QOS|Assoc)(?:Max|Grp|Min)")
_JOB_ID_RE = re.compile(r"^\d{1,16}(?:_\d{1,8})?$")
_SLURM_MEM_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGTPE]?)(?:i?B)?([cn]?)\s*$", re.IGNORECASE)
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

_MEM_UNIT_BYTES = {
    "": 1,
    "K": 1024,
    "M": 1024 ** 2,
    "G": 1024 ** 3,
    "T": 1024 ** 4,
    "P": 1024 ** 5,
    "E": 1024 ** 6,
}

_ACTIVE_JOB_STATES = {
    "RUNNING",
    "PENDING",
    "CONFIGURING",
    "COMPLETING",
    "RESIZING",
    "SUSPENDED",
    "REQUEUED",
    "STAGE_OUT",
}


def is_valid_job_id(value: str | None) -> bool:
    """Return True for a concrete Slurm job ID (``4815160`` or ``4815800_1``)."""
    return bool(value and _JOB_ID_RE.match(value.strip()))


def parse_slurm_mem_bytes(value: str | None) -> int | None:
    """Parse Slurm memory values (e.g. ``18432512K``, ``42.5G``, ``0``) into bytes."""
    raw = (value or "").strip()
    if not raw or raw.upper() in {"N/A", "NONE", "UNLIMITED", "?"}:
        return None
    match = _SLURM_MEM_RE.match(raw)
    if not match:
        return None
    num = to_float(match.group(1), -1.0)
    if num < 0:
        return None
    unit = (match.group(2) or "").upper()
    return round(num * _MEM_UNIT_BYTES.get(unit, 1))


def parse_req_mem_bytes(req_mem: str | None, alloc_cpus: int = 1, alloc_nodes: int = 1) -> int:
    """Parse Slurm ``ReqMem`` (including per-CPU ``Mc`` or per-node ``Gn`` suffixes) into total bytes."""
    raw = (req_mem or "").strip()
    if not raw:
        return 0
    match = _SLURM_MEM_RE.match(raw)
    if not match:
        return 0
    num = to_float(match.group(1), 0.0)
    unit = (match.group(2) or "M").upper()
    scope = (match.group(3) or "").lower()
    base = round(num * _MEM_UNIT_BYTES.get(unit, 1024 ** 2))
    if scope == "c":
        return base * max(alloc_cpus, 1)
    if scope == "n":
        return base * max(alloc_nodes, 1)
    return base


def parse_total_cpu_seconds(text: str | None) -> float:
    """Parse Slurm ``TotalCPU`` strings (``MM:SS.fff``, ``HH:MM:SS``, ``D-HH:MM:SS``) into seconds."""
    raw = (text or "").strip()
    if not raw or raw.upper() in {"N/A", "NONE", "INVALID"}:
        return 0.0
    days = 0
    if "-" in raw:
        d_part, raw = raw.split("-", 1)
        if not d_part.isdigit():
            return 0.0
        days = int(d_part)
    parts = raw.split(":")
    try:
        if len(parts) == 3:
            hours = int(parts[0])
            mins = int(parts[1])
            secs = float(parts[2])
        elif len(parts) == 2:
            hours = 0
            mins = int(parts[0])
            secs = float(parts[1])
        elif len(parts) == 1:
            hours = 0
            mins = 0
            secs = float(parts[0])
        else:
            return 0.0
    except ValueError:
        return 0.0
    return round(days * 86400.0 + hours * 3600.0 + mins * 60.0 + secs, 3)


def to_int(value: str | None, default: int = 0) -> int:
    try:
        return int(float(value or ""))
    except (TypeError, ValueError):
        return default


def to_float(value: str | None, default: float = 0.0) -> float:
    try:
        return float(value or "")
    except (TypeError, ValueError):
        return default


def parse_kv_line(line: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for match in _KV_RE.finditer(line):
        fields[match.group(1)] = match.group(2).strip()
    return fields


def _gpu_count_from_tres(tres: str) -> int:
    match = _TRES_GPU_RE.search(tres or "")
    return to_int(match.group(1) if match else "0")


def _cpu_count_from_tres(tres: str) -> int:
    match = _TRES_CPU_RE.search(tres or "")
    return to_int(match.group(1) if match else "0")


def _mem_mb_from_tres(tres: str) -> int:
    match = _TRES_MEM_RE.search(tres or "")
    if not match:
        return 0
    val = to_float(match.group(1), 0.0)
    unit = (match.group(2) or "M").upper()
    scale = {"K": 1 / 1024.0, "M": 1.0, "G": 1024.0, "T": 1024.0 * 1024.0, "P": 1024.0 ** 3}.get(unit, 1.0)
    return round(val * scale)


def _gpu_entries(value: str) -> list[tuple[str, int]]:
    """``(type, count)`` of every ``gpu[:type][:count]`` entry in a node's Gres or a job's request."""
    entries = []
    for item in re.sub(r"\([^)]*\)", "", value or "").split(","):  # without "(S:0-3)", the sockets
        # Some Slurm fields write the count as "gres/gpu=2".
        name, *rest = re.split(r"[:=]", re.sub(r"^gres[/:]", "", item.strip()))
        if name == "gpu":
            count = int(rest.pop()) if rest and rest[-1].isdigit() else 1
            entries.append((":".join(rest), count))
    return entries


def mig_request(value: str) -> int:
    """MIG slices in a job's GPU request."""
    return sum(count for gpu_type, count in _gpu_entries(value) if _MIG_TYPE_RE.search(gpu_type))


def gpu_request(value: str) -> int:
    """Whole GPUs in a job's request; MIG slices are counted by :func:`mig_request`."""
    return sum(count for gpu_type, count in _gpu_entries(value) if not _MIG_TYPE_RE.search(gpu_type))


def _job_gpus_from_tres(tres: str) -> tuple[int, int]:
    """Whole GPUs and MIG slices allocated to a job; Slurm's ``gres/gpu`` total counts both alike."""
    slices = sum(int(count) for gpu_type, count in _TRES_TYPED_GPU_RE.findall(tres or "") if _MIG_TYPE_RE.search(gpu_type))
    return max(_gpu_count_from_tres(tres) - slices, 0), slices


def _model_from_gres(gres: str) -> str:
    lower = (gres or "").lower()
    for token, label in (("h200", "NVIDIA H200"), ("h100", "NVIDIA H100"), ("a100", "NVIDIA A100"), ("l40s", "NVIDIA L40S")):
        if token in lower:
            return label
    return "GPU"


# Memory per GPU in GB, from the Madar hardware specification. Used memory is
# not available: the login node cannot read NVML on the compute nodes.
_GPU_MEMORY_GB = {"NVIDIA H200": 141}


_BLOCKED_REASONS = {
    "Dependency",
    "DependencyNeverSatisfied",
    "JobHeldUser",
    "JobHeldAdmin",
    "JobArrayTaskLimit",
    "BeginTime",
    "ReqNodeNotAvail",
    "PartitionTimeLimit",
    "PartitionNodeLimit",
    "PartitionDown",
    "PartitionInactive",
    "PartitionConfig",
    "Reservation",
    "InvalidAccount",
    "InvalidQOS",
    "BadConstraints",
    "Licenses",
}


def reason_key(reason: str) -> str:
    """Extract the primary Slurm reason token before trailing details like ', UnavailableNodes:...'."""
    return re.split(r"[,\s(]", (reason or "").strip(), maxsplit=1)[0]


def is_job_eligible(status: str, reason: str) -> bool:
    """Return True when a pending job is actively competing for resources rather than held or blocked."""
    if status != "PENDING":
        return False
    key = reason_key(reason)
    if not key:
        return True
    if key in _BLOCKED_REASONS or _BLOCKED_REASON_PREFIX_RE.match(key):
        return False
    return True


def expand_nodelist(nodelist: str, limit: int = 256) -> list[str]:
    """Expand a Slurm compact hostlist like ``gpu-[01-03,05],dgx-01`` into individual node names."""
    text = (nodelist or "").strip()
    if not text or text == "(null)":
        return []
    tokens: list[str] = []
    depth = 0
    start = 0
    for idx, ch in enumerate(text):
        if ch == "[":
            depth += 1
        elif ch == "]" and depth > 0:
            depth -= 1
        elif ch == "," and depth == 0:
            tok = text[start:idx].strip()
            if tok:
                tokens.append(tok)
            start = idx + 1
    tail = text[start:].strip()
    if tail:
        tokens.append(tail)

    expanded: list[str] = []
    for tok in tokens:
        match = _NODELIST_BRACKET_RE.match(tok)
        if not match:
            expanded.append(tok)
            if len(expanded) >= limit:
                return expanded[:limit]
            continue
        prefix, body, suffix = match.groups()
        for part in body.split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                lo_s, hi_s = part.split("-", 1)
                if lo_s.isdigit() and hi_s.isdigit():
                    lo, hi = int(lo_s), int(hi_s)
                    width = len(lo_s)
                    if lo <= hi:
                        for num in range(lo, min(hi + 1, lo + limit - len(expanded))):
                            expanded.append(f"{prefix}{num:0{width}d}{suffix}")
                            if len(expanded) >= limit:
                                return expanded[:limit]
                        continue
            expanded.append(f"{prefix}{part}{suffix}")
            if len(expanded) >= limit:
                return expanded[:limit]
    return expanded


def array_task_count(job_id: str) -> int:
    """Count pending tasks represented by a collapsed Slurm array ID like ``4815800_[2-6%2]``."""
    match = _ARRAY_SPEC_RE.search((job_id or "").strip())
    if not match:
        return 1
    body, throttle_s = match.groups()
    total = 0
    for part in body.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if ":" in part:
            part, step_s = part.split(":", 1)
            step = max(to_int(step_s, 1), 1)
        if "-" in part:
            lo_s, hi_s = part.split("-", 1)
            if lo_s.isdigit() and hi_s.isdigit():
                lo, hi = int(lo_s), int(hi_s)
                if hi >= lo:
                    total += (hi - lo) // step + 1
                    continue
        if part.isdigit():
            total += 1
    count = max(total, 1)
    if throttle_s and throttle_s.isdigit():
        throttle = int(throttle_s)
        if throttle > 0:
            return min(count, throttle)
    return count


def parse_duration_hours(text: str, default: float = 168.0) -> float:
    raw = (text or "").strip()
    if not raw:
        return default
    days = 0
    if "-" in raw:
        d_part, raw = raw.split("-", 1)
        days = to_int(d_part, 0)
    parts = [ to_int(p, 0) for p in raw.split(":") ]
    hours = parts[0] if len(parts) > 0 else 0
    mins = parts[1] if len(parts) > 1 else 0
    secs = parts[2] if len(parts) > 2 else 0
    total = days * 24.0 + hours + mins / 60.0 + secs / 3600.0
    return total if total > 0 else default


def parse_slurm_seconds(text: str) -> int | None:
    """Parse Slurm ``squeue`` time strings (``MM:SS``, ``HH:MM:SS``, ``D-HH:MM:SS``) into seconds."""
    raw = (text or "").strip()
    if not raw or raw.upper() in {"UNLIMITED", "INFINITE", "NOT_SET", "N/A", "INVALID", "NONE"}:
        return None
    has_days = "-" in raw
    days = 0
    if has_days:
        d_part, raw = raw.split("-", 1)
        if not d_part.isdigit():
            return None
        days = int(d_part)
    parts = raw.split(":")
    if not all(p.isdigit() for p in parts):
        return None
    nums = [int(p) for p in parts]
    if has_days:
        hours = nums[0] if len(nums) > 0 else 0
        mins = nums[1] if len(nums) > 1 else 0
        secs = nums[2] if len(nums) > 2 else 0
    elif len(nums) == 3:
        hours, mins, secs = nums
    elif len(nums) == 2:
        hours, mins, secs = 0, nums[0], nums[1]
    elif len(nums) == 1:
        hours, mins, secs = 0, 0, nums[0]
    else:
        return None
    return days * 86400 + hours * 3600 + mins * 60 + secs


def parse_priority_config(raw: str) -> dict:
    kv: dict[str, str] = {}
    for line in raw.splitlines():
        if "=" not in line:
            continue
        k, _, v = line.partition("=")
        kv[k.strip()] = v.strip()

    w_fairshare = to_int(kv.get("PriorityWeightFairShare"), 50000)
    w_age = to_int(kv.get("PriorityWeightAge"), 1000)
    w_partition = to_int(kv.get("PriorityWeightPartition"), 1000)
    w_jobsize = to_int(kv.get("PriorityWeightJobSize"), 0)
    w_qos = to_int(kv.get("PriorityWeightQOS"), 0)
    w_assoc = to_int(kv.get("PriorityWeightAssoc"), 0)
    max_age_str = kv.get("PriorityMaxAge", "7-00:00:00")
    decay_str = kv.get("PriorityDecayHalfLife", "7-00:00:00")
    max_age_hours = parse_duration_hours(max_age_str, 168.0)
    decay_hours = parse_duration_hours(decay_str, 168.0)
    ku_max_fs = 0.0625
    ku_max_fs_pts = round(ku_max_fs * w_fairshare)

    return {
        "priority_type": kv.get("PriorityType", "priority/multifactor"),
        "priority_flags": kv.get("PriorityFlags", "NO_FAIR_TREE"),
        "decay_half_life": decay_str,
        "decay_half_life_days": round(decay_hours / 24.0, 1),
        "calc_period": kv.get("PriorityCalcPeriod", "00:05:00"),
        "max_age": max_age_str,
        "max_age_days": round(max_age_hours / 24.0, 1),
        "max_age_hours": round(max_age_hours, 1),
        "favor_small": kv.get("PriorityFavorSmall", "no"),
        "dampening_factor": to_int(kv.get("FairShareDampeningFactor"), 1),
        "scheduler_type": kv.get("SchedulerType", "sched/backfill"),
        "preempt_mode": kv.get("PreemptMode", "OFF"),
        "enforce": kv.get("AccountingStorageEnforce", "associations,limits,qos"),
        "weights": {
            "fairshare": w_fairshare,
            "age": w_age,
            "partition": w_partition,
            "jobsize": w_jobsize,
            "qos": w_qos,
            "assoc": w_assoc,
        },
        "age_points_per_hour": round(w_age / max(max_age_hours, 1.0), 2),
        "age_points_per_day": round(w_age / max(max_age_hours / 24.0, 1.0), 1),
        "ku_max_fairshare": ku_max_fs,
        "ku_max_fairshare_points": ku_max_fs_pts,
        "ku_max_base_priority": ku_max_fs_pts + w_partition,
    }


def parse_sprio(raw: str) -> dict[str, dict]:
    sprio_map: dict[str, dict] = {}
    for line in raw.splitlines():
        parts = [p.strip() for p in line.strip().split("|")]
        if len(parts) < 8:
            continue
        job_id = parts[0]
        if not job_id or not job_id[0].isdigit():
            continue
        sprio_map[job_id] = {
            "priority": to_int(parts[1]),
            "age": to_int(parts[2]),
            "fairshare": to_int(parts[3]),
            "jobsize": to_int(parts[4]),
            "partition": to_int(parts[5]),
            "qos": to_int(parts[6]),
            "nice": to_int(parts[7]),
            "age_norm": to_float(parts[8]) if len(parts) > 8 else 0.0,
            "fairshare_norm": to_float(parts[9]) if len(parts) > 9 else 0.0,
        }
    return sprio_map


def parse_sshare(
    raw: str,
    weight_fairshare: int = 50000,
    weight_partition: int = 1000,
) -> tuple[dict[str, dict], list[dict]]:
    accounts_share: dict[str, dict] = {}
    user_rows: list[dict] = []
    for line in raw.splitlines():
        if "|" not in line:
            continue
        parts = line.split("|")
        if len(parts) < 8:
            continue
        acct_raw = parts[0]
        acct = acct_raw.strip()
        if not acct or acct.lower() == "account":
            continue
        depth = len(acct_raw) - len(acct_raw.lstrip(" "))
        user = parts[1].strip()
        raw_shares = parts[2].strip()
        norm_shares = to_float(parts[3].strip())
        raw_usage = to_int(parts[4].strip())
        norm_usage = to_float(parts[5].strip())
        effectv_usage = to_float(parts[6].strip())
        fairshare = to_float(parts[7].strip())
        tres_run_mins = parts[9].strip() if len(parts) > 9 else ""
        gpu_run_mins = _gpu_count_from_tres(tres_run_mins)
        fs_points = round(fairshare * weight_fairshare)
        base_prio = fs_points + weight_partition

        entry = {
            "account": acct,
            "user": user,
            "depth": depth,
            "raw_shares": raw_shares,
            "norm_shares": round(norm_shares, 6),
            "raw_usage": raw_usage,
            "raw_usage_hours": round(raw_usage / 3600.0, 1),
            "norm_usage": round(norm_usage, 6),
            "effectv_usage": round(effectv_usage, 6),
            "fairshare": round(fairshare, 6),
            "fairshare_points": fs_points,
            "base_priority": base_prio,
            "gpu_run_mins": gpu_run_mins,
        }
        if not user:
            accounts_share[acct] = entry
        else:
            user_rows.append(entry)

    for urow in user_rows:
        parent_acct = accounts_share.get(urow["account"])
        urow["account_raw_usage"] = parent_acct["raw_usage"] if parent_acct else urow["raw_usage"]
        urow["account_raw_usage_hours"] = parent_acct["raw_usage_hours"] if parent_acct else urow["raw_usage_hours"]
        urow["account_gpu_run_mins"] = parent_acct["gpu_run_mins"] if parent_acct else urow["gpu_run_mins"]

    return accounts_share, user_rows


def build_qos_payload(qos_lines: list[str], my_qos_lines: list[str], my_job_lines: list[str]) -> list[dict]:
    """Describe every QoS: its limits, whether the user may use it, and how
    many of the user's jobs currently count against it.

    ``qos_lines`` are ``Name|Priority|MaxWall|MaxJobsPU|MaxSubmitPU`` rows,
    ``my_qos_lines`` the comma-separated QoS lists of the user's associations
    and ``my_job_lines`` ``QoS|State`` rows for the user's queued jobs.
    """
    allowed = {name.strip() for line in my_qos_lines for name in line.split(",") if name.strip()}
    running: dict[str, int] = {}
    submitted: dict[str, int] = {}
    for line in my_job_lines:
        name, _, state = line.partition("|")
        name = name.strip()
        if not name:
            continue
        submitted[name] = submitted.get(name, 0) + 1
        if state.strip() == "RUNNING":
            running[name] = running.get(name, 0) + 1

    def limit(value: str) -> int | None:
        return int(value) if value.strip().isdigit() else None

    rows = []
    for line in qos_lines:
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 5 or not parts[0]:
            continue
        name = parts[0]
        rows.append({
            "name": name,
            "priority": to_int(parts[1]),
            "max_wall": parts[2],
            "max_jobs_per_user": limit(parts[3]),
            "max_submit_per_user": limit(parts[4]),
            "available": name in allowed,
            "my_running": running.get(name, 0),
            "my_submitted": submitted.get(name, 0),
        })
    # The user's own QoS first, then by QoS priority.
    rows.sort(key=lambda row: (not row["available"], row["priority"], row["name"]))
    return rows


_SUBMIT_LIMIT_FIELDS = ("GrpJobs", "GrpSubmit", "MaxJobs", "MaxSubmit")


def parse_assoc_limits(raw: str) -> dict:
    """Parse ``sacctmgr -nP show assoc`` rows into account and user job limits."""
    accounts: dict[str, dict] = {}
    users: dict[tuple[str, str], dict] = {}
    for line in raw.splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 3 + len(_SUBMIT_LIMIT_FIELDS) or not parts[0]:
            continue
        acct, user, parent = parts[0], parts[1], parts[2]
        limits = dict(zip(_SUBMIT_LIMIT_FIELDS, parts[3:]))
        if user:
            users[(acct, user)] = limits
        else:
            accounts[acct] = {"parent": parent, "limits": limits}
    return {"accounts": accounts, "users": users}


def _submit_block(assoc_limits: dict | None, account: str, user: str) -> str:
    """Return e.g. ``"GrpSubmit=0"`` when a zero job limit on the user's
    association, the account or any parent account forbids submitting."""
    if not assoc_limits:
        return ""

    def zero_limit(limits: dict) -> str:
        for field in _SUBMIT_LIMIT_FIELDS:
            if limits.get(field) == "0":
                return f"{field}=0"
        return ""

    blocked = zero_limit(assoc_limits["users"].get((account, user), {}))
    seen: set[str] = set()
    current = account
    while not blocked and current and current not in seen:
        seen.add(current)
        info = assoc_limits["accounts"].get(current)
        if not info:
            break
        blocked = zero_limit(info["limits"])
        if blocked and current != account:
            blocked += f" ({current})"
        current = info["parent"]
    return blocked


def parse_jobs(
    raw: str,
    sprio_map: dict[str, dict] | None = None,
    accounts_share: dict[str, dict] | None = None,
    weights: dict[str, int] | None = None,
) -> list[dict]:
    jobs = []
    smap = sprio_map or {}
    ashare = accounts_share or {}
    w_fs = (weights or {}).get("fairshare", 50000)
    w_part = (weights or {}).get("partition", 1000)
    w_age = (weights or {}).get("age", 1000)

    for line in raw.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 8:
            continue
        job_id, name, owner, partition, gres, elapsed, status, node = parts[:8]
        reason = parts[8].strip().strip("()") if len(parts) > 8 else ""
        if reason.lower() in {"none", "null", "(null)"}:
            reason = ""
        priority = to_int(parts[9].strip(), 0) if len(parts) > 9 else 0
        account = parts[10].strip() if len(parts) > 10 else ""
        qos = parts[11].strip() if len(parts) > 11 else "normal"
        time_limit = parts[12].strip() if len(parts) > 12 else ""
        node_clean = node.strip() if node.strip() != "(null)" else ""
        expanded_nodes = expand_nodelist(node_clean)
        raw_nodes = to_int(parts[13].strip(), 0) if len(parts) > 13 else 0
        node_count = max(raw_nodes, len(expanded_nodes), 1)
        # Unlike %b (GRES per node), %C is already the job total (or per array task).
        cpus = max(to_int(parts[14].strip(), 0), 0) if len(parts) > 14 else 0
        gpus_per_node = gpu_request(gres)
        total_job_gpus = gpus_per_node * node_count
        mig_slices = mig_request(gres) * node_count
        task_count = array_task_count(job_id) if status != "RUNNING" else 1

        base_job_id = job_id.split("_")[0]
        sp = smap.get(job_id) or smap.get(base_job_id)
        acct_info = ashare.get(account)

        if sp:
            prio_val = priority or sp["priority"]
            fs_pts = sp["fairshare"]
            part_pts = sp["partition"]
            age_pts = sp["age"]
            qos_pts = sp["qos"]
            js_pts = sp["jobsize"]
            fs_norm = sp["fairshare_norm"] or (acct_info["fairshare"] if acct_info else round(fs_pts / max(w_fs, 1), 6))
            age_norm = sp["age_norm"] or round(age_pts / max(w_age, 1), 6)
            in_sprio = True
        else:
            prio_val = priority
            part_pts = w_part if prio_val >= w_part else 0
            acct_fs_pts = acct_info["fairshare_points"] if acct_info else 0
            fs_pts = min(acct_fs_pts, max(prio_val - part_pts, 0))
            age_pts = max(prio_val - part_pts - fs_pts, 0)
            qos_pts = 0
            js_pts = 0
            fs_norm = acct_info["fairshare"] if acct_info else round(fs_pts / max(w_fs, 1), 6)
            age_norm = min(round(age_pts / max(w_age, 1), 6), 1.0)
            in_sprio = False

        eligible = is_job_eligible(status, reason)
        elapsed_s = parse_slurm_seconds(elapsed)
        limit_s = parse_slurm_seconds(time_limit)
        remaining_s = (
            max(limit_s - elapsed_s, 0)
            if status == "RUNNING" and elapsed_s is not None and limit_s is not None
            else None
        )
        prio_breakdown = {
            "fairshare": fs_pts,
            "partition": part_pts,
            "age": age_pts,
            "qos": qos_pts,
            "jobsize": js_pts,
            "fairshare_norm": round(fs_norm, 6),
            "age_norm": round(age_norm, 6),
            "in_sprio": in_sprio,
        }
        # Slurm subtracts the nice value from the sum of the factors.
        if sp and sp["nice"]:
            prio_breakdown["nice"] = sp["nice"]
        jobs.append({
            "id": job_id,
            "name": name,
            "owner": owner,
            "account": account,
            "qos": qos,
            "partition": partition,
            "gpus": total_job_gpus,
            "cpus": cpus,
            "task_count": task_count,
            "elapsed": elapsed,
            "time_limit": time_limit,
            "remaining_seconds": remaining_s,
            "status": status,
            "node": node_clean,
            "reason": reason,
            "priority": prio_val,
            "eligible": eligible,
            "prio_breakdown": prio_breakdown,
        })
        if mig_slices:
            jobs[-1]["mig_slices"] = mig_slices
    return jobs


def split_jobs_by_kind(jobs: list[dict], node_partitions: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    """Split jobs into ``(gpu_jobs, cpu_jobs)`` by the partition they are in.

    A pending job may name several partitions; one GPU partition among them
    makes it a GPU job. Without node data for its partition, the request decides.
    """
    gpu_jobs: list[dict] = []
    cpu_jobs: list[dict] = []
    for job in jobs:
        kinds = {node_partitions[p]["kind"] for p in job["partition"].split(",") if p in node_partitions}
        is_gpu = "gpu" in kinds if kinds else (job["gpus"] > 0 or "mig_slices" in job)
        (gpu_jobs if is_gpu else cpu_jobs).append(job)
    return gpu_jobs, cpu_jobs


def tag_job_ownership(jobs: list[dict], ssh_user: str, group_accounts: set[str], member_users: set[str]) -> None:
    """Set ``is_mine`` / ``is_group`` / ``is_teammate`` on every job."""
    # An unknown login name must match nothing, not jobs with an empty owner.
    group_users = set(member_users) | ({ssh_user} if ssh_user else set())
    group_users |= {job["owner"] for job in jobs if job.get("account") in group_accounts and job.get("owner")}
    for job in jobs:
        is_mine = bool(ssh_user) and job["owner"] == ssh_user
        is_group = (job.get("account") in group_accounts) or (job["owner"] in group_users)
        job["is_mine"] = is_mine
        job["is_group"] = is_group
        job["is_teammate"] = is_group and not is_mine


def parse_partitions(raw: str) -> dict[str, dict]:
    partitions: dict[str, dict] = {}
    for line in raw.splitlines():
        fields = parse_kv_line(line)
        name = fields.get("PartitionName", "").strip()
        if not name:
            continue
        allow_accounts = fields.get("AllowAccounts", "ALL").strip()
        allow_groups = fields.get("AllowGroups", "ALL").strip()
        partitions[name] = {
            "name": name,
            "allow_accounts": allow_accounts,
            "allow_groups": allow_groups,
            "restricted": allow_accounts.upper() not in {"ALL", ""},
            "priority_job_factor": to_int(fields.get("PriorityJobFactor"), 1),
            "priority_tier": to_int(fields.get("PriorityTier"), 1),
            "max_time": fields.get("MaxTime", ""),
            "preempt_mode": fields.get("PreemptMode", "OFF"),
        }
    return partitions


_GENERIC_SHARED_ACCOUNTS = {
    "root",
    "ku",
    "gl",
    "exporter",
    "ku--default-g",
    "gl--default-g",
    "ku--default-g-ipa",
}


def build_priority_payload(
    config: dict,
    all_jobs: list[dict],
    accounts_share: dict[str, dict],
    user_rows: list[dict],
    ssh_user: str,
    partitions_map: dict[str, dict],
    assoc_limits: dict | None = None,
) -> dict:
    acct_job_stats: dict[str, dict] = {}
    jobs_by_owner: dict[str, list[dict]] = {}
    my_acct_job_counts: dict[str, list[int]] = {}
    for job in all_jobs:
        owner = job["owner"]
        jobs_by_owner.setdefault(owner, []).append(job)
        acct = job.get("account") or ""
        if not acct:
            continue
        st = acct_job_stats.setdefault(
            acct,
            {"running_jobs": 0, "running_gpus": 0, "pending_jobs": 0, "pending_gpus": 0, "users": set()},
        )
        st["users"].add(owner)
        is_running = job["status"] == "RUNNING"
        tasks = job.get("task_count", 1)
        demand_gpus = job["gpus"] * tasks
        if is_running:
            st["running_jobs"] += 1
            st["running_gpus"] += job["gpus"]
        else:
            st["pending_jobs"] += tasks
            st["pending_gpus"] += demand_gpus
        if ssh_user and owner == ssh_user:
            counts = my_acct_job_counts.setdefault(acct, [0, 0, 0])
            if is_running:
                counts[0] += 1
            else:
                counts[1] += tasks
                counts[2] += demand_gpus

    # An unknown login name must match nothing, not rows/jobs with an empty user.
    my_user_rows = [r for r in user_rows if ssh_user and r["user"] == ssh_user]
    my_acct_names = {r["account"] for r in my_user_rows}
    if ssh_user:
        for job in jobs_by_owner.get(ssh_user, ()):
            if job.get("account"):
                my_acct_names.add(job["account"])

    my_group_accounts = sorted(my_acct_names - _GENERIC_SHARED_ACCOUNTS) or sorted(my_acct_names)
    my_group_acct_set = set(my_group_accounts)

    group_member_rows = [r for r in user_rows if r["account"] in my_group_acct_set]
    group_member_users = {r["user"] for r in group_member_rows if r["user"]}
    tag_job_ownership(all_jobs, ssh_user, my_group_acct_set, group_member_users)

    group_members: list[dict] = []
    seen_members: set[tuple[str, str]] = set()
    for row in group_member_rows:
        m_user = row["user"]
        m_acct = row["account"]
        if not m_user or (m_acct, m_user) in seen_members:
            continue
        seen_members.add((m_acct, m_user))
        m_jobs = jobs_by_owner.get(m_user, ())
        m_run_jobs = 0
        m_run_gpus = 0
        m_pend_jobs = 0
        m_pend_gpus = 0
        for j in m_jobs:
            if j["status"] == "RUNNING":
                m_run_jobs += 1
                m_run_gpus += j["gpus"]
            else:
                t_cnt = j.get("task_count", 1)
                m_pend_jobs += t_cnt
                m_pend_gpus += j["gpus"] * t_cnt
        acct_raw = max(row.get("account_raw_usage", 0), 1)
        usage_share_pct = round(min((row["raw_usage"] / acct_raw) * 100.0, 100.0), 1) if row.get("account_raw_usage", 0) > 0 else 0.0
        group_members.append({
            "user": m_user,
            "account": m_acct,
            "is_me": bool(ssh_user) and m_user == ssh_user,
            "raw_usage": row["raw_usage"],
            "raw_usage_hours": row["raw_usage_hours"],
            "account_raw_usage_hours": row.get("account_raw_usage_hours", 0.0),
            "usage_share_pct": usage_share_pct,
            "fairshare": row["fairshare"],
            "fairshare_points": row["fairshare_points"],
            "running_jobs": m_run_jobs,
            "running_gpus": m_run_gpus,
            "pending_jobs": m_pend_jobs,
            "pending_gpus": m_pend_gpus,
            "total_jobs": m_run_jobs + m_pend_jobs,
        })

    group_members.sort(
        key=lambda m: (
            0 if m["is_me"] else 1,
            -m["total_jobs"],
            -m["running_gpus"],
            -m["raw_usage"],
            m["user"],
        )
    )

    group_jobs_all = [j for j in all_jobs if j.get("is_group")]
    teammate_jobs_all = [j for j in all_jobs if j.get("is_teammate")]
    primary_group_acct = my_group_accounts[0] if my_group_accounts else ""
    primary_group_info = accounts_share.get(primary_group_acct, {})
    group_summary = {
        "accounts": my_group_accounts,
        "primary_account": primary_group_acct,
        "fairshare_points": primary_group_info.get("fairshare_points", 0),
        "base_priority": primary_group_info.get("base_priority", 0),
        "account_raw_usage_hours": primary_group_info.get("raw_usage_hours", 0.0),
        "effectv_usage": primary_group_info.get("effectv_usage", 0.0),
        "member_count": len(group_members),
        "active_member_count": sum(1 for m in group_members if m["total_jobs"] > 0),
        "total_jobs": len(group_jobs_all),
        "running_jobs": sum(1 for j in group_jobs_all if j["status"] == "RUNNING"),
        "running_gpus": sum(j["gpus"] for j in group_jobs_all if j["status"] == "RUNNING"),
        "pending_jobs": sum(j.get("task_count", 1) for j in group_jobs_all if j["status"] != "RUNNING"),
        "pending_gpus": sum(j["gpus"] * j.get("task_count", 1) for j in group_jobs_all if j["status"] != "RUNNING"),
        "teammate_total_jobs": len(teammate_jobs_all),
        "teammate_running_jobs": sum(1 for j in teammate_jobs_all if j["status"] == "RUNNING"),
        "teammate_running_gpus": sum(j["gpus"] for j in teammate_jobs_all if j["status"] == "RUNNING"),
        "teammate_pending_jobs": sum(j.get("task_count", 1) for j in teammate_jobs_all if j["status"] != "RUNNING"),
        "teammate_pending_gpus": sum(j["gpus"] * j.get("task_count", 1) for j in teammate_jobs_all if j["status"] != "RUNNING"),
        "members": group_members,
    }

    enriched_user_accounts = []
    seen_user_accts = set()
    for row in my_user_rows:
        acct_name = row["account"]
        if acct_name in seen_user_accts:
            continue
        seen_user_accts.add(acct_name)
        my_running, my_pending, my_pending_gpus = my_acct_job_counts.get(acct_name, (0, 0, 0))
        grp_st = acct_job_stats.get(acct_name, {"running_jobs": 0, "running_gpus": 0, "pending_jobs": 0, "pending_gpus": 0})
        submit_block = _submit_block(assoc_limits, acct_name, ssh_user)
        enriched_user_accounts.append({
            **row,
            "can_submit": not submit_block,
            "submit_block": submit_block,
            "my_running_jobs": my_running,
            "my_pending_jobs": my_pending,
            "my_pending_gpus": my_pending_gpus,
            "group_running_jobs": grp_st["running_jobs"],
            "group_running_gpus": grp_st["running_gpus"],
            "group_pending_jobs": grp_st["pending_jobs"],
            "group_pending_gpus": grp_st["pending_gpus"],
        })
    enriched_user_accounts.sort(key=lambda x: (not x["can_submit"], -x["base_priority"], x["account"]))

    pending_jobs = [j for j in all_jobs if j["status"] != "RUNNING"]
    pending_jobs.sort(key=lambda j: (-j["priority"], 0 if j["eligible"] else 1, j["id"]))

    groups_map: dict[tuple, dict] = {}
    for job in pending_jobs:
        key = (job["owner"], job["account"], job["partition"], job["priority"], job["reason"], job["eligible"])
        if key not in groups_map:
            groups_map[key] = {
                "owner": job["owner"],
                "account": job["account"],
                "partition": job["partition"],
                "priority": job["priority"],
                "reason": job["reason"],
                "eligible": job["eligible"],
                "is_mine": job.get("is_mine", False),
                "is_group": job.get("is_group", False),
                "is_teammate": job.get("is_teammate", False),
                "job_count": 0,
                "total_gpus": 0,
                "sample_job_id": job["id"],
                "sample_job_name": job["name"],
                "time_limit": job.get("time_limit", ""),
                "prio_breakdown": job["prio_breakdown"],
                "job_ids": [],
            }
        grp = groups_map[key]
        tasks = job.get("task_count", 1)
        grp["job_count"] += tasks
        grp["total_gpus"] += job["gpus"] * tasks
        if len(grp["job_ids"]) < 6:
            grp["job_ids"].append(job["id"])

    queue_groups = list(groups_map.values())
    queue_groups.sort(key=lambda g: (-g["priority"], 0 if g["eligible"] else 1, g["sample_job_id"]))

    eligible_rank = 0
    cum_eligible_gpus = 0
    cum_eligible_jobs = 0
    for grp in queue_groups:
        grp["gpus_ahead"] = cum_eligible_gpus
        grp["jobs_ahead"] = cum_eligible_jobs
        if grp["eligible"]:
            eligible_rank += 1
            grp["eligible_rank"] = eligible_rank
            cum_eligible_gpus += grp["total_gpus"]
            cum_eligible_jobs += grp["job_count"]
        else:
            grp["eligible_rank"] = None

    my_pending_groups = [g for g in queue_groups if g["is_mine"]]
    my_top_pending = my_pending_groups[0] if my_pending_groups else None
    # Accounts that cannot accept jobs sort last and are never the "best" one.
    my_best_acct = next((a for a in enriched_user_accounts if a["can_submit"]), None)
    my_active_acct = (
        next((a for a in enriched_user_accounts if a["my_pending_jobs"] > 0 or a["my_running_jobs"] > 0), None)
        or my_best_acct
        or (enriched_user_accounts[0] if enriched_user_accounts else None)
    )

    accounts_list: list[dict] = []
    for acct_name, info in accounts_share.items():
        if acct_name in {"root", "ku", "gl", "exporter", "gl--default-g", "ku--default-g-ipa"}:
            continue
        st = acct_job_stats.get(acct_name, {"running_jobs": 0, "running_gpus": 0, "pending_jobs": 0, "pending_gpus": 0, "users": set()})
        is_active = st["running_jobs"] > 0 or st["pending_jobs"] > 0
        is_mine = acct_name in my_acct_names
        if not is_active and not is_mine and info["raw_usage"] == 0:
            continue
        accounts_list.append({
            **info,
            "is_mine": is_mine,
            "is_active": is_active,
            "running_jobs": st["running_jobs"],
            "running_gpus": st["running_gpus"],
            "pending_jobs": st["pending_jobs"],
            "pending_gpus": st["pending_gpus"],
            "active_users_count": len(st["users"]),
        })

    accounts_list.sort(
        key=lambda a: (
            0 if (a["is_active"] or a["is_mine"]) else 1,
            -a["fairshare_points"],
            -a["running_gpus"],
            a["account"],
        )
    )

    summary = {
        "ssh_user": ssh_user,
        "my_current_priority": (
            my_top_pending["priority"]
            if my_top_pending
            else (my_active_acct["base_priority"] if my_active_acct else 0)
        ),
        "my_current_account": (
            my_top_pending["account"]
            if my_top_pending
            else (my_active_acct["account"] if my_active_acct else "")
        ),
        "my_best_account": my_best_acct["account"] if my_best_acct else "",
        "my_best_base_priority": my_best_acct["base_priority"] if my_best_acct else 0,
        "my_best_fairshare_points": my_best_acct["fairshare_points"] if my_best_acct else 0,
        "my_eligible_rank": my_top_pending["eligible_rank"] if my_top_pending else None,
        "my_gpus_ahead": my_top_pending["gpus_ahead"] if my_top_pending else cum_eligible_gpus,
        "my_jobs_ahead": my_top_pending["jobs_ahead"] if my_top_pending else cum_eligible_jobs,
        "my_pending_jobs": sum(g["job_count"] for g in my_pending_groups),
        "my_pending_gpus": sum(g["total_gpus"] for g in my_pending_groups),
        "total_pending_groups": len(queue_groups),
        "eligible_groups_count": eligible_rank,
        "eligible_jobs_count": cum_eligible_jobs,
        "eligible_gpus_total": cum_eligible_gpus,
        "highest_pending_priority": queue_groups[0]["priority"] if queue_groups else 0,
        "lowest_pending_priority": queue_groups[-1]["priority"] if queue_groups else 0,
    }

    return {
        "config": config,
        "summary": summary,
        "group": group_summary,
        "user_accounts": enriched_user_accounts,
        "queue_groups": queue_groups,
        "accounts": accounts_list[:60],
        "partitions": list(partitions_map.values()),
    }


_DOWN_STATES = {
    "DOWN",
    "FAIL",
    "FAILING",
    "INVAL",
    "NOT_RESPONDING",
    "POWER_DOWN",
    "POWERED_DOWN",
    "POWERING_DOWN",
}
_DRAIN_STATES = {
    "DRAIN",
    "DRAINED",
    "DRAINING",
    "MAINT",
    "REBOOT_REQUESTED",
    "REBOOT_ISSUED",
}


def classify_node_state(
    state: str,
    reason: str,
    node_partitions: list[str] | None = None,
    partitions_map: dict[str, dict] | None = None,
) -> dict:
    raw_state = (state or "").upper().strip()
    tokens = {tok.rstrip("*~$#@!") for tok in raw_state.split("+") if tok}
    reason_raw = (reason or "").strip()
    if reason_raw.lower() in {"none", "(null)"}:
        reason_raw = ""
    reason_short = _REASON_BRACKET_RE.sub("", reason_raw).strip()
    parts_list = node_partitions or []
    pmap = partitions_map or {}

    if tokens & _DOWN_STATES or "*" in raw_state:
        return {
            "mode": "down",
            "badge": "DOWN",
            "label": "节点离线 (DOWN)",
            "reason": reason_raw,
            "reason_short": reason_short or "节点无响应或已下线",
            "planned": False,
        }
    if tokens & _DRAIN_STATES:
        if "MAINT" in tokens:
            badge, label = "MAINT", "系统维护中 (MAINT)"
        elif "REBOOT_REQUESTED" in tokens or "REBOOT_ISSUED" in tokens:
            badge, label = "REBOOT", "等待重启维护"
        else:
            badge, label = "DRAIN", "维护排空中 (DRAIN)"
        return {
            "mode": "drain",
            "badge": badge,
            "label": label,
            "reason": reason_raw,
            "reason_short": reason_short or "暂停接收新任务",
            "planned": False,
        }
    if "RESERVED" in tokens:
        return {
            "mode": "reserved",
            "badge": "RESV",
            "label": "节点预留 (RESERVED)",
            "reason": reason_raw,
            "reason_short": reason_short or "资源已预留",
            "planned": False,
        }

    restricted_parts = [pmap[p] for p in parts_list if p in pmap and pmap[p].get("restricted")]
    unrestricted_parts = [p for p in parts_list if p not in pmap or not pmap[p].get("restricted")]
    if restricted_parts and not unrestricted_parts:
        part = restricted_parts[0]
        accounts = part["allow_accounts"]
        return {
            "mode": "restricted",
            "badge": "ADMIN",
            "label": f"受限分区 ({part['name']})",
            "reason": f"Partition {part['name']} AllowAccounts={accounts}",
            "reason_short": f"仅限 {accounts} 账户",
            "planned": False,
        }

    return {
        "mode": "normal",
        "badge": "PLANNED" if "PLANNED" in tokens else "",
        "label": "",
        "reason": reason_raw,
        "reason_short": reason_short,
        "planned": "PLANNED" in tokens,
    }


def _node_partition_names(fields: dict[str, str]) -> list[str]:
    return [p.strip() for p in fields.get("Partitions", "").split(",") if p.strip()]


def _node_cpu_mem(fields: dict[str, str]) -> tuple[int, int, int, int]:
    """``(cpu_total, cpu_allocated, mem_total_mb, mem_allocated_mb)`` of one ``scontrol show node`` record."""
    cfg_tres = fields.get("CfgTRES", "")
    alloc_tres = fields.get("AllocTRES", "")
    cpu_total = _cpu_count_from_tres(cfg_tres)
    cpu_allocated = min(_cpu_count_from_tres(alloc_tres), cpu_total)
    mem_total_mb = to_int(fields.get("RealMemory"), 0) or _mem_mb_from_tres(cfg_tres)
    mem_alloc_raw = to_int(fields.get("AllocMem"), 0) or _mem_mb_from_tres(alloc_tres)
    mem_alloc_mb = min(mem_alloc_raw, mem_total_mb) if mem_total_mb else mem_alloc_raw
    return cpu_total, cpu_allocated, mem_total_mb, mem_alloc_mb


def parse_node_partitions(raw: str) -> dict[str, dict]:
    """Per-partition totals of nodes, cores and memory from ``scontrol show node``.

    ``kind`` is ``"gpu"`` when at least one of the partition's nodes has a GPU,
    otherwise ``"cpu"``. Free cores on nodes that take no new jobs count as
    unavailable instead of idle, like the "other" column of ``sinfo -o %C``.
    """
    totals: dict[str, dict] = {}
    for line in raw.splitlines():
        fields = parse_kv_line(line)
        names = _node_partition_names(fields)
        if not names:
            continue
        has_gpu = "gpu" in fields.get("Gres", "").lower()
        cpu_total, cpu_allocated, mem_total_mb, mem_alloc_mb = _node_cpu_mem(fields)
        # Without partitions, so a restricted partition does not hide the node's own state.
        state_info = classify_node_state(fields.get("State", ""), fields.get("Reason", ""))
        available = state_info["mode"] == "normal"
        if not available:
            node_group = "nodes_unavailable"
        elif cpu_total and cpu_allocated >= cpu_total:
            node_group = "nodes_full"
        elif cpu_allocated:
            node_group = "nodes_mixed"
        else:
            node_group = "nodes_idle"
        for name in names:
            part = totals.setdefault(name, {
                "name": name, "kind": "cpu",
                "nodes_total": 0, "nodes_full": 0, "nodes_mixed": 0, "nodes_idle": 0, "nodes_unavailable": 0,
                "cpu_total": 0, "cpu_allocated": 0, "cpu_idle": 0, "cpu_unavailable": 0,
                "mem_total_mb": 0, "mem_allocated_mb": 0,
                "unavailable_nodes": [],
            })
            if has_gpu:
                part["kind"] = "gpu"
            part["nodes_total"] += 1
            part[node_group] += 1
            part["cpu_total"] += cpu_total
            part["cpu_allocated"] += cpu_allocated
            part["cpu_idle" if available else "cpu_unavailable"] += cpu_total - cpu_allocated
            part["mem_total_mb"] += mem_total_mb
            part["mem_allocated_mb"] += mem_alloc_mb
            if not available:
                part["unavailable_nodes"].append({
                    "name": fields.get("NodeName", "unknown"),
                    "state": fields.get("State", "").upper(),
                    "reason": state_info["reason_short"],
                })
    return totals


def build_cpu_payload(
    cpu_jobs: list[dict],
    node_partitions: dict[str, dict],
    partitions_map: dict[str, dict],
    list_limit: int,
) -> dict:
    """The CPU-only side of the queue: partition totals, job counts and the job list.

    Kept apart from the GPU ``jobs`` so GPU statistics, the priority ladder and
    the tray are unaffected. The list holds at most ``list_limit`` running and
    ``list_limit`` pending jobs plus all own/group jobs; the counts cover all jobs.
    """
    running = [job for job in cpu_jobs if job["status"] == "RUNNING"]
    pending = [job for job in cpu_jobs if job["status"] != "RUNNING"]
    partitions = []
    for name, totals in node_partitions.items():
        if totals["kind"] != "cpu":
            continue
        info = partitions_map.get(name, {})
        part_pending = [job for job in pending if name in job["partition"].split(",")]
        row = {key: value for key, value in totals.items() if key not in {"kind", "mem_total_mb", "mem_allocated_mb"}}
        row.update({
            "mem_total_gb": round(totals["mem_total_mb"] / 1024.0, 1),
            "mem_allocated_gb": round(totals["mem_allocated_mb"] / 1024.0, 1),
            "max_time": info.get("max_time", ""),
            "restricted": info.get("restricted", False),
            "running_jobs": sum(1 for job in running if job["partition"] == name),
            "pending_jobs": len(part_pending),
            "pending_cpus": sum(job["cpus"] * job["task_count"] for job in part_pending),
        })
        partitions.append(row)
    partitions.sort(key=lambda part: (-part["cpu_total"], part["name"]))
    listed = [
        job
        for group in (running, pending)
        for index, job in enumerate(group)
        if index < list_limit or job.get("is_mine") or job.get("is_group")
    ]
    return {
        "summary": {
            "total_jobs": len(cpu_jobs),
            "running_jobs": len(running),
            "running_cpus": sum(job["cpus"] for job in running),
            "pending_jobs": len(pending),
            "pending_cpus": sum(job["cpus"] * job["task_count"] for job in pending),
        },
        "partitions": partitions,
        "jobs": listed,
    }


def _node_gpus(gres: str, cfg_tres: str, alloc_tres: str) -> dict:
    """Whole cards and MIG slices of one node.

    Slurm's ``gres/gpu`` totals count a slice of a card like a whole one, so
    the slices are taken out of them. ``share_count`` is the number of physical
    cards, sliced ones included.
    """
    entries = _gpu_entries(gres)
    allocated_by_type = {gpu_type: int(count) for gpu_type, count in _TRES_TYPED_GPU_RE.findall(alloc_tres)}
    slices = []
    sevenths = 0
    for gpu_type, count in entries:
        match = _MIG_TYPE_RE.search(gpu_type)
        if match:
            slices.append({
                "type": gpu_type,
                "profile": match.group(1),
                "total": count,
                "allocated": allocated_by_type.get(gpu_type, 0),
            })
            sevenths += int(match.group(2)) * count
    units = _gpu_count_from_tres(cfg_tres) or sum(count for _, count in entries)
    total = max(units - sum(item["total"] for item in slices), 0)
    allocated = _gpu_count_from_tres(alloc_tres)
    if slices:
        allocated = min(allocated - sum(item["allocated"] for item in slices), total)
    whole_types = {gpu_type for gpu_type, _ in entries if not _MIG_TYPE_RE.search(gpu_type)}
    return {
        "total": total,
        "allocated": allocated,
        "share_count": total + (sevenths + 6) // 7,
        "gres_type": whole_types.pop() if len(whole_types) == 1 else "",
        "mig": slices,
    }


def parse_nodes(
    raw: str,
    jobs: list[dict],
    partitions_map: dict[str, dict] | None = None,
) -> tuple[list[dict], list[dict]]:
    nodes: list[dict] = []
    gpus: list[dict] = []
    jobs_by_node: dict[str, list[tuple[dict, int]]] = {}
    for job in jobs:
        if job["status"] == "RUNNING" and job["node"] and job["gpus"] > 0:
            job_nodes = expand_nodelist(job["node"])
            if not job_nodes:
                continue
            per_node_gpus = max(job["gpus"] // len(job_nodes), 1)
            for nname in job_nodes:
                jobs_by_node.setdefault(nname, []).append((job, per_node_gpus))

    for line in raw.splitlines():
        fields = parse_kv_line(line)
        gres = fields.get("Gres", "")
        if "gpu" not in gres.lower():
            continue
        node_name = fields.get("NodeName", "unknown")
        node_gpus = _node_gpus(gres, fields.get("CfgTRES", ""), fields.get("AllocTRES", ""))
        total = node_gpus["total"]
        allocated = node_gpus["allocated"]
        cpu_total, cpu_allocated, mem_total_mb, mem_alloc_mb = _node_cpu_mem(fields)
        cpu_free = cpu_total - cpu_allocated
        mem_free_mb = max(mem_total_mb - mem_alloc_mb, 0)
        mem_total_gb = round(mem_total_mb / 1024.0, 1) if mem_total_mb else 0.0
        mem_alloc_gb = round(mem_alloc_mb / 1024.0, 1) if mem_total_mb else 0.0
        mem_free_gb = round(mem_free_mb / 1024.0, 1) if mem_total_mb else 0.0
        state = fields.get("State", "").upper()
        reason = fields.get("Reason", "")
        node_partitions = _node_partition_names(fields)
        state_info = classify_node_state(state, reason, node_partitions, partitions_map)
        node_jobs = jobs_by_node.get(node_name, [])
        allocated_jobs: list[dict] = []
        for job, per_node_gpus in node_jobs:
            allocated_jobs.extend([job] * per_node_gpus)
        model = _model_from_gres(gres)
        # An idle GPU is "stranded" when the node lacks its per-GPU share of CPU
        # cores (64 cores / 8 GPUs = 8 on Madar) or falls below a usable per-GPU
        # RAM floor (1/4 of a GPU's proportional share, capped at 32 GiB).
        cards = node_gpus["share_count"]
        cpus_per_gpu = cpu_total // cards if total else 0
        min_mem_per_gpu_mb = min(mem_total_mb // (cards * 4), 32768) if (total and mem_total_mb) else 0
        idle_gpus = max(total - allocated, 0) if state_info["mode"] == "normal" else 0
        usable_by_cpu = cpu_free // cpus_per_gpu if cpus_per_gpu else idle_gpus
        usable_by_mem = mem_free_mb // min_mem_per_gpu_mb if min_mem_per_gpu_mb else idle_gpus
        stranded_by_cpu = max(idle_gpus - usable_by_cpu, 0)
        stranded_by_mem = max(idle_gpus - usable_by_mem, 0)
        stranded_gpus = max(idle_gpus - min(usable_by_cpu, usable_by_mem), 0)
        if stranded_by_cpu and stranded_by_mem:
            stranded_reason = "cpu+mem"
        elif stranded_by_cpu:
            stranded_reason = "cpu"
        elif stranded_by_mem:
            stranded_reason = "mem"
        else:
            stranded_reason = ""
        rem_candidates = [
            job["remaining_seconds"]
            for job, _ in node_jobs
            if job.get("remaining_seconds") is not None
        ]
        next_free_seconds = min(rem_candidates) if (state_info["mode"] == "normal" and rem_candidates) else None
        nodes.append({
            "name": node_name,
            "model": model,
            "gres_type": node_gpus["gres_type"],
            "total": total,
            "allocated": allocated,
            "mig": node_gpus["mig"],
            "cpu_total": cpu_total,
            "cpu_allocated": cpu_allocated,
            "cpu_free": cpu_free,
            "cpus_per_gpu": cpus_per_gpu,
            "mem_total_gb": mem_total_gb,
            "mem_allocated_gb": mem_alloc_gb,
            "mem_free_gb": mem_free_gb,
            "stranded_gpus": stranded_gpus,
            "stranded_reason": stranded_reason,
            "next_free_seconds": next_free_seconds,
            "state": state,
            "partitions": node_partitions,
            "mode": state_info["mode"],
            "reason": state_info["reason_short"],
            "reason_full": state_info["reason"],
        })
        for index in range(total):
            job = allocated_jobs[index] if index < len(allocated_jobs) else None
            busy = index < allocated or job is not None
            if busy:
                status = "busy"
                substatus = state_info["mode"]
                utilization = 100
                util_display = "100%"
                util_label = f"ALLOC · {state_info['badge']}" if state_info["mode"] != "normal" else "ALLOC"
                process = job["name"] if job else "Allocated by Slurm"
                owner = job["owner"] if job else state_info["reason_short"]
            elif state_info["mode"] in {"down", "drain", "reserved", "restricted"}:
                status = "maintenance"
                substatus = state_info["mode"]
                utilization = 0
                util_display = state_info["badge"]
                util_label = (
                    "OFFLINE"
                    if state_info["mode"] == "down"
                    else ("受限分区" if state_info["mode"] == "restricted" else "不可调度")
                )
                process = state_info["label"]
                owner = state_info["reason_short"]
            else:
                status = "idle"
                substatus = "planned" if state_info["planned"] else "idle"
                utilization = 0
                util_display = "0%"
                util_label = "ALLOC · PLANNED" if state_info["planned"] else "ALLOC"
                process = "Available (已预排期)" if state_info["planned"] else "Available"
                owner = ""

            gpus.append({
                "id": f"{node_name} / GPU {index + 1:02d}",
                "node": node_name,
                "model": model,
                "utilization": utilization,
                "util_display": util_display,
                "util_label": util_label,
                "memory_used": None,
                "memory_total": _GPU_MEMORY_GB.get(model),
                "temperature": None,
                "power": None,
                "power_limit": None,
                "status": status,
                "substatus": substatus,
                "node_state": state,
                "node_reason": state_info["reason"] or state_info["reason_short"],
                "process": process,
                "owner": owner,
                "job_id": job["id"] if (busy and job) else "",
                "remaining_seconds": job.get("remaining_seconds") if (busy and job) else None,
            })
    return nodes, gpus


def normalize_sacct_state(raw_state: str | None) -> str:
    """Normalize ``CANCELLED by 100012345`` or ``OUT_OF_MEMORY+`` to its primary token."""
    text = (raw_state or "").strip()
    if not text:
        return "UNKNOWN"
    return text.split()[0].rstrip("+").upper()


def parse_exit_code(raw_exit: str | None) -> tuple[int, int]:
    """Parse Slurm ``ExitCode`` (``status:signal``) into integer pair."""
    text = (raw_exit or "").strip()
    if ":" not in text:
        return (to_int(text, 0), 0)
    left, _, right = text.partition(":")
    return (to_int(left, 0), to_int(right, 0))


def classify_history_diagnosis(
    state: str,
    exit_status: int,
    exit_signal: int,
    elapsed_seconds: int,
    cpus: int,
    node_alloc_mem_gb: float,
    mem_efficiency_pct: float | None,
    cpu_efficiency_pct: float | None,
) -> str:
    """Classify a historical job into an actionable outcome / resource diagnosis tag."""
    if state == "OUT_OF_MEMORY" or (
        state in {"FAILED", "OUT_OF_MEMORY"} and (exit_signal == 9 or exit_status == 137)
    ):
        return "oom"
    if state == "TIMEOUT":
        return "timeout"
    if state in {"NODE_FAIL", "BOOT_FAIL", "SYSTEM_FAILURE"}:
        return "node_fail"
    if state == "PREEMPTED":
        return "preempted"
    if state == "CANCELLED":
        return "cancelled"
    if state in _ACTIVE_JOB_STATES:
        return "active"
    if state != "COMPLETED" or exit_status != 0 or exit_signal != 0:
        return "failed"
    if elapsed_seconds >= 300 and node_alloc_mem_gb >= 32.0 and mem_efficiency_pct is not None and mem_efficiency_pct < 25.0:
        return "over_mem"
    if elapsed_seconds >= 300 and cpus >= 8 and cpu_efficiency_pct is not None and cpu_efficiency_pct < 20.0:
        return "over_cpu"
    return "healthy"


_RECENT_JOB_ID_RE = re.compile(r"^(\d+)(?:_(?:\d+|\[.*))?$")
_TRES_NODE_RE = re.compile(r"(?:^|,)node=(\d+)")
_WAITING_JOB_STATES = {"PENDING", "CONFIGURING", "REQUEUED"}


def parse_recent_jobs(lines: list[str]) -> list[dict] | None:
    """The user's own jobs from the probe's ``sacct`` listing, one entry per job or array task.

    ``phase`` is ``pending``, ``running`` or how the job ended: ``completed``,
    ``cancelled``, ``oom``, ``timeout``, ``node_fail``, ``preempted`` or ``failed``.
    Array tasks that never started share one row (``4815800_[2-6]``, ``tasks`` = 5).
    Returns ``None`` if sacct did not answer, which is not the same as "no jobs".
    """
    if "SACCT|ok" not in lines:
        return None
    rows: dict[str, list[str]] = {}
    oom_steps: dict[str, int | None] = {}
    for line in lines:
        parts = line.split("|", 8)
        if len(parts) < 9:
            continue
        job_id, _, step = parts[0].strip().partition(".")
        # The components of a heterogeneous job are "123+0", "123+1", ...; the first stands for the job.
        job_id, _, component = job_id.partition("+")
        if component not in {"", "0"} or not _RECENT_JOB_ID_RE.match(job_id):
            continue
        if not step:
            rows[job_id] = parts
        elif normalize_sacct_state(parts[1]) == "OUT_OF_MEMORY":
            oom_steps[job_id] = parse_slurm_mem_bytes(parts[6])

    jobs = []
    for job_id, (_, state_raw, exit_code, elapsed, cpus, tres, _, node, name) in rows.items():
        state = normalize_sacct_state(state_raw)
        if job_id in oom_steps and state in {"FAILED", "CANCELLED"}:
            state = "OUT_OF_MEMORY"
        if state in _ACTIVE_JOB_STATES:
            phase = "pending" if state in _WAITING_JOB_STATES else "running"
        else:
            exit_status, exit_signal = parse_exit_code(exit_code)
            phase = classify_history_diagnosis(state, exit_status, exit_signal, 0, 0, 0.0, None, None)
            phase = "completed" if phase == "healthy" else phase
        gpus, mig_slices = _job_gpus_from_tres(tres)
        node_count = _TRES_NODE_RE.search(tres)
        max_rss = oom_steps.get(job_id)
        jobs.append({
            "id": job_id,
            "array": job_id.partition("_")[0] if "_" in job_id else "",
            "tasks": array_task_count(re.sub(r"%\d+\]$", "]", job_id)),
            "name": name.strip() or job_id,
            "state": state,
            "phase": phase,
            "exit_code": exit_code.strip() or "0:0",
            "elapsed": elapsed.strip(),
            "ran": bool(parse_slurm_seconds(elapsed)),
            "node": "" if node.strip() in {"None assigned", "(null)"} else node.strip(),
            "gpus": gpus,
            "mig_slices": mig_slices,
            "cpus": to_int(cpus, 0),
            "mem_gb": round(_mem_mb_from_tres(tres) / 1024.0 / (int(node_count.group(1)) if node_count else 1), 1),
            "max_rss_gb": round(max_rss / 1024.0 ** 3, 1) if max_rss else None,
        })
    return jobs


def _job_numeric_sort_key(job_id: str) -> tuple[int, int]:
    base, _, task = job_id.partition("_")
    return (to_int(base, 0), to_int(task, 0))


def parse_sacct_history(raw: str, include_active: bool = False) -> dict:
    """Parse ``sacct -n -P`` output (allocation + step rows) into per-job efficiency records."""
    grouped: dict[str, dict] = {}
    user = ""
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped == "__MADAR_SACCT__":
            continue
        if stripped.startswith("USER|") and stripped.count("|") == 1:
            user = stripped.partition("|")[2].strip()
            continue
        parts = line.split("|")
        if len(parts) < 19:
            continue
        raw_job_id = parts[0].strip()
        if not raw_job_id or "[" in raw_job_id:
            continue
        base_id = raw_job_id.split(".", 1)[0].strip()
        if not is_valid_job_id(base_id):
            continue
        entry = grouped.setdefault(
            base_id,
            {"parent": None, "max_rss_bytes": None, "max_step_cpu": 0.0, "step_state_oom": False},
        )
        rss_val = parse_slurm_mem_bytes(parts[14])
        if rss_val is not None:
            prev_rss = entry["max_rss_bytes"]
            entry["max_rss_bytes"] = rss_val if prev_rss is None else max(prev_rss, rss_val)
        step_cpu = parse_total_cpu_seconds(parts[15])
        if step_cpu > entry["max_step_cpu"]:
            entry["max_step_cpu"] = step_cpu
        row_state = normalize_sacct_state(parts[5])
        if row_state == "OUT_OF_MEMORY":
            entry["step_state_oom"] = True
        if "." not in raw_job_id:
            entry["parent"] = parts

    jobs: list[dict] = []
    gib = float(1024 ** 3)
    for base_id, info in grouped.items():
        parts = info["parent"]
        if not parts:
            continue
        state_raw = parts[5].strip()
        state = "OUT_OF_MEMORY" if info["step_state_oom"] and normalize_sacct_state(state_raw) in {"FAILED", "CANCELLED", "OUT_OF_MEMORY"} else normalize_sacct_state(state_raw)
        if not include_active and state in _ACTIVE_JOB_STATES:
            continue

        name = parts[1].strip()
        account = parts[2].strip()
        partition = parts[3].strip()
        qos = parts[4].strip() or "normal"
        exit_code = parts[6].strip() or "0:0"
        exit_status, exit_signal = parse_exit_code(exit_code)
        elapsed_str = parts[7].strip()
        elapsed_raw = to_int(parts[8].strip(), -1)
        elapsed_seconds = elapsed_raw if elapsed_raw >= 0 else (parse_slurm_seconds(elapsed_str) or 0)
        time_limit = parts[9].strip()
        if time_limit.lower() in {"partition_limit", "none", "(null)"}:
            time_limit = ""
        limit_seconds = parse_slurm_seconds(time_limit)
        time_eff = (
            round(min(elapsed_seconds / limit_seconds * 100.0, 100.0), 1)
            if limit_seconds and limit_seconds > 0 and elapsed_seconds > 0
            else None
        )

        req_mem_raw = parts[10].strip()
        alloc_cpus = max(to_int(parts[11].strip(), 0), 0)
        alloc_nodes = max(to_int(parts[12].strip(), 1), 1)
        alloc_tres = parts[13].strip()
        if not alloc_cpus:
            alloc_cpus = _cpu_count_from_tres(alloc_tres)
        gpus, mig_slices = _job_gpus_from_tres(alloc_tres)
        gpu_model = _model_from_gres(alloc_tres) if gpus > 0 else ""

        tres_mem_mb = _mem_mb_from_tres(alloc_tres)
        alloc_mem_bytes = tres_mem_mb * (1024 ** 2) if tres_mem_mb > 0 else parse_req_mem_bytes(req_mem_raw, alloc_cpus, alloc_nodes)
        alloc_mem_gb = round(alloc_mem_bytes / gib, 2) if alloc_mem_bytes > 0 else 0.0
        # Slurm MaxRSS reports peak RSS of a single node/task, so compare multi-node
        # jobs against per-node allocated RAM rather than multi-node aggregate RAM.
        node_alloc_mem_bytes = alloc_mem_bytes / max(alloc_nodes, 1) if alloc_mem_bytes > 0 else 0.0
        node_alloc_mem_gb = round(node_alloc_mem_bytes / gib, 2) if node_alloc_mem_bytes > 0 else 0.0

        max_rss_bytes = info["max_rss_bytes"]
        max_rss_gb = round(max_rss_bytes / gib, 2) if max_rss_bytes is not None else None
        mem_eff = (
            round(min(max_rss_bytes / node_alloc_mem_bytes * 100.0, 100.0), 1)
            if max_rss_bytes is not None and node_alloc_mem_bytes > 0 and elapsed_seconds > 0
            else None
        )

        parent_cpu = parse_total_cpu_seconds(parts[15])
        total_cpu_seconds = max(parent_cpu, info["max_step_cpu"])
        core_wall_seconds = alloc_cpus * elapsed_seconds
        cpu_eff = (
            round(min(total_cpu_seconds / core_wall_seconds * 100.0, 100.0), 1)
            if core_wall_seconds > 0 and elapsed_seconds >= 10 and total_cpu_seconds > 0
            else (0.0 if core_wall_seconds > 0 and elapsed_seconds >= 10 and state == "COMPLETED" else None)
        )

        start_ts = parts[16].strip()
        if start_ts.lower() in {"unknown", "none", "n/a"}:
            start_ts = ""
        end_ts = parts[17].strip()
        if end_ts.lower() in {"unknown", "none", "n/a"}:
            end_ts = ""
        node_clean = parts[18].strip()
        if node_clean.lower() in {"none assigned", "(null)", "none"}:
            node_clean = ""
        work_dir = "|".join(parts[19:]).strip() if len(parts) >= 20 else ""

        gpu_hours = round(gpus * elapsed_seconds / 3600.0, 2) if gpus > 0 and elapsed_seconds > 0 else 0.0
        diagnosis = classify_history_diagnosis(
            state=state,
            exit_status=exit_status,
            exit_signal=exit_signal,
            elapsed_seconds=elapsed_seconds,
            cpus=alloc_cpus,
            node_alloc_mem_gb=node_alloc_mem_gb,
            mem_efficiency_pct=mem_eff,
            cpu_efficiency_pct=cpu_eff,
        )

        jobs.append({
            "id": base_id,
            "name": name,
            "account": account,
            "partition": partition,
            "qos": qos,
            "state": state,
            "state_raw": state_raw,
            "exit_code": exit_code,
            "exit_status": exit_status,
            "exit_signal": exit_signal,
            "elapsed": elapsed_str,
            "elapsed_seconds": elapsed_seconds,
            "time_limit": time_limit,
            "limit_seconds": limit_seconds,
            "time_efficiency_pct": time_eff,
            "gpus": gpus,
            "gpu_model": gpu_model,
            "cpus": alloc_cpus,
            "nodes": alloc_nodes,
            "node": node_clean,
            "req_mem": req_mem_raw,
            "alloc_mem_gb": alloc_mem_gb,
            "node_alloc_mem_gb": node_alloc_mem_gb,
            "max_rss_gb": max_rss_gb,
            "mem_efficiency_pct": mem_eff,
            "total_cpu_seconds": total_cpu_seconds,
            "cpu_efficiency_pct": cpu_eff,
            "gpu_hours": gpu_hours,
            "start": start_ts,
            "end": end_ts,
            "work_dir": work_dir,
            "diagnosis": diagnosis,
        })
        if mig_slices:
            jobs[-1]["mig_slices"] = mig_slices

    jobs.sort(key=lambda j: (j["end"] or j["start"] or "", _job_numeric_sort_key(j["id"])), reverse=True)

    completed_jobs = [j for j in jobs if j["state"] == "COMPLETED"]
    oom_count = sum(1 for j in jobs if j["diagnosis"] == "oom")
    timeout_count = sum(1 for j in jobs if j["diagnosis"] == "timeout")
    cancelled_count = sum(1 for j in jobs if j["state"] == "CANCELLED")
    failed_count = sum(
        1 for j in jobs if j["diagnosis"] in {"oom", "timeout", "node_fail", "failed"}
    )
    inefficient_count = sum(1 for j in jobs if j["diagnosis"] in {"over_mem", "over_cpu"})
    total_gpu_hours = round(sum(j["gpu_hours"] for j in jobs), 1)
    failed_gpu_hours = round(
        sum(j["gpu_hours"] for j in jobs if j["diagnosis"] in {"oom", "timeout", "node_fail", "failed"}),
        1,
    )
    mem_samples = [
        j["mem_efficiency_pct"]
        for j in completed_jobs
        if j["elapsed_seconds"] >= 60 and j["mem_efficiency_pct"] is not None
    ]
    cpu_samples = [
        j["cpu_efficiency_pct"]
        for j in completed_jobs
        if j["elapsed_seconds"] >= 60 and j["cpu_efficiency_pct"] is not None
    ]

    return {
        "user": user,
        "jobs": jobs,
        "summary": {
            "total_jobs": len(jobs),
            "completed_jobs": len(completed_jobs),
            "failed_jobs": failed_count,
            "oom_jobs": oom_count,
            "timeout_jobs": timeout_count,
            "cancelled_jobs": cancelled_count,
            "inefficient_jobs": inefficient_count,
            "total_gpu_hours": total_gpu_hours,
            "failed_gpu_hours": failed_gpu_hours,
            "avg_mem_efficiency_pct": round(sum(mem_samples) / len(mem_samples), 1) if mem_samples else None,
            "avg_cpu_efficiency_pct": round(sum(cpu_samples) / len(cpu_samples), 1) if cpu_samples else None,
        },
    }


def normalize_terminal_log(raw: str, max_lines: int = 250) -> dict:
    """Clean terminal log output: strip ANSI sequences and fold ``\\r`` progress-bar updates."""
    cap = max(10, min(int(max_lines), 1000))
    if not raw:
        return {"text": "", "lines": 0, "total_lines": 0, "truncated_lines": False}
    cleaned = _ANSI_OSC_RE.sub("", raw)
    cleaned = _ANSI_CSI_RE.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", "\n")

    folded_lines: list[str] = []
    for raw_line in cleaned.split("\n"):
        if "\r" in raw_line:
            buf: list[str] = []
            for seg in raw_line.split("\r"):
                if not seg:
                    continue
                if len(seg) >= len(buf):
                    buf = list(seg)
                else:
                    buf[:len(seg)] = list(seg)
            line = "".join(buf)
        else:
            line = raw_line
        if "\x08" in line:
            bs_buf: list[str] = []
            for ch in line:
                if ch == "\x08":
                    if bs_buf:
                        bs_buf.pop()
                else:
                    bs_buf.append(ch)
            line = "".join(bs_buf)
        folded_lines.append(line)

    if folded_lines and folded_lines[-1] == "":
        folded_lines.pop()

    total_lines = len(folded_lines)
    kept = folded_lines[-cap:] if total_lines > cap else folded_lines
    return {
        "text": "\n".join(kept),
        "lines": len(kept),
        "total_lines": total_lines,
        "truncated_lines": total_lines > len(kept),
    }


def expand_slurm_path_pattern(
    pattern: str,
    job_id: str,
    user: str = "",
    job_name: str = "",
    node: str = "",
) -> str:
    """Expand Slurm filename placeholders (``%j``, ``%A``, ``%a``, ``%u``, ``%x``, ``%N``)."""
    text = (pattern or "").strip()
    if not text or "%" not in text:
        return text
    base_id, has_us, task_id = (job_id or "").partition("_")
    first_node = (expand_nodelist(node, limit=1) or [""])[0]
    mapping = {
        "%": "%",
        "j": job_id,
        "J": job_id,
        "A": base_id,
        "a": task_id if has_us else "0",
        "u": user,
        "x": job_name,
        "N": first_node,
    }
    out: list[str] = []
    idx = 0
    while idx < len(text):
        if text[idx] == "%" and idx + 1 < len(text) and text[idx + 1] in mapping:
            out.append(mapping[text[idx + 1]])
            idx += 2
        else:
            out.append(text[idx])
            idx += 1
    return "".join(out)


def _parse_kv_lines(lines: list[str]) -> dict[str, str]:
    meta: dict[str, str] = {}
    for line in lines:
        key, sep, val = line.partition("|")
        if sep:
            meta[key.strip()] = val.strip()
    return meta


def parse_job_inspect(
    sections: dict[str, list[str]],
    job_id: str,
    max_lines: int = 250,
    max_bytes: int = 65536,
) -> dict:
    """Combine ``scontrol``, ``sacct`` and log-tail sections into a single job inspection payload."""
    jmeta = _parse_kv_lines(sections.get("jmeta", []))
    user = jmeta.get("USER", "")
    if jmeta.get("FORBIDDEN") == "yes":
        return {
            "ok": False,
            "error_kind": "forbidden",
            "error": "Only your own jobs can be inspected",
        }

    scontrol_lines = [ln for ln in sections.get("scontrol", []) if ln.strip()]
    sc_fields = parse_kv_line(scontrol_lines[0]) if scontrol_lines else {}

    sacct_parsed = parse_sacct_history("\n".join(sections.get("sacct", [])), include_active=True)
    sacct_job = next(
        (j for j in sacct_parsed["jobs"] if j["id"] == job_id),
        sacct_parsed["jobs"][0] if sacct_parsed["jobs"] else None,
    )

    sacct_ext_out = ""
    sacct_ext_err = ""
    sacct_submit_line = ""
    for line in sections.get("sacct_ext", []):
        parts = line.split("|")
        if len(parts) >= 3 and parts[0].strip() == job_id:
            sacct_ext_out = parts[1].strip()
            sacct_ext_err = parts[2].strip()
            sacct_submit_line = "|".join(parts[3:]).strip() if len(parts) >= 4 else ""
            break

    if not sc_fields and not sacct_job:
        return {
            "ok": False,
            "error_kind": "not_found",
            "error": f"Job {job_id} was not found in Slurm queue or accounting history",
        }

    sc_user_raw = sc_fields.get("UserId", "")
    sc_user = sc_user_raw.split("(", 1)[0].strip() if sc_user_raw else ""
    owner = sc_user or user
    name = sc_fields.get("JobName") or (sacct_job["name"] if sacct_job else "")
    state = (sc_fields.get("JobState") or (sacct_job["state"] if sacct_job else "UNKNOWN")).upper()
    reason = sc_fields.get("Reason", "")
    if reason.lower() in {"none", "(null)"}:
        reason = ""
    account = sc_fields.get("Account") or (sacct_job["account"] if sacct_job else "")
    partition = sc_fields.get("Partition") or (sacct_job["partition"] if sacct_job else "")
    qos = sc_fields.get("QOS") or (sacct_job["qos"] if sacct_job else "normal")
    node = sc_fields.get("NodeList") or (sacct_job["node"] if sacct_job else "")
    if node.lower() in {"(null)", "none", "none assigned"}:
        node = ""
    work_dir = sc_fields.get("WorkDir") or (sacct_job["work_dir"] if sacct_job else "")
    command = sc_fields.get("Command") or sacct_submit_line
    exit_code = sc_fields.get("ExitCode") or (sacct_job["exit_code"] if sacct_job else "0:0")
    elapsed = sc_fields.get("RunTime") or (sacct_job["elapsed"] if sacct_job else "")
    time_limit = sc_fields.get("TimeLimit") or (sacct_job["time_limit"] if sacct_job else "")
    submit_time = sc_fields.get("SubmitTime", "")
    start_time = sc_fields.get("StartTime") or (sacct_job["start"] if sacct_job else "")
    end_time = sc_fields.get("EndTime") or (sacct_job["end"] if sacct_job else "")
    for ts_name, ts_val in (("submit", submit_time), ("start", start_time), ("end", end_time)):
        if ts_val.lower() in {"unknown", "none", "n/a"}:
            if ts_name == "submit":
                submit_time = ""
            elif ts_name == "start":
                start_time = ""
            else:
                end_time = ""

    sc_tres = sc_fields.get("TRES") or sc_fields.get("AllocTRES") or sc_fields.get("ReqTRES") or ""
    gpus, mig_slices = _job_gpus_from_tres(sc_tres)
    if sacct_job and (sacct_job["gpus"] or "mig_slices" in sacct_job):
        gpus, mig_slices = sacct_job["gpus"], sacct_job.get("mig_slices", 0)
    elif not (gpus or mig_slices):
        gpus, mig_slices = (count(sc_fields.get("TresPerNode", "")) for count in (gpu_request, mig_request))
    cpus = to_int(sc_fields.get("NumCPUs"), 0) or (sacct_job["cpus"] if sacct_job else _cpu_count_from_tres(sc_tres))
    nodes_cnt = to_int(sc_fields.get("NumNodes"), 0) or (sacct_job["nodes"] if sacct_job else 1)
    tres_mem_mb = _mem_mb_from_tres(sc_tres)
    alloc_mem_gb = (
        sacct_job["alloc_mem_gb"]
        if (sacct_job and sacct_job["alloc_mem_gb"] > 0)
        else (round(tres_mem_mb / 1024.0, 2) if tres_mem_mb > 0 else 0.0)
    )

    out_meta = _parse_kv_lines(sections.get("stdout_meta", []))
    err_meta = _parse_kv_lines(sections.get("stderr_meta", []))
    out_path = out_meta.get("PATH") or expand_slurm_path_pattern(
        sc_fields.get("StdOut") or sacct_ext_out,
        job_id=job_id,
        user=owner,
        job_name=name,
        node=node,
    )
    err_path = err_meta.get("PATH") or expand_slurm_path_pattern(
        sc_fields.get("StdErr") or sacct_ext_err,
        job_id=job_id,
        user=owner,
        job_name=name,
        node=node,
    )

    out_raw = "\n".join(sections.get("stdout", []))
    out_size = to_int(out_meta.get("SIZE"), 0)
    out_norm = normalize_terminal_log(out_raw, max_lines=max_lines)

    err_merged = err_meta.get("MERGED") == "yes" or (bool(out_path) and (not err_path or err_path == out_path))
    err_raw = "" if err_merged else "\n".join(sections.get("stderr", []))
    err_size = to_int(err_meta.get("SIZE"), 0)
    err_norm = normalize_terminal_log(err_raw, max_lines=max_lines) if not err_merged else {
        "text": "",
        "lines": 0,
        "total_lines": 0,
        "truncated_lines": False,
    }

    return {
        "ok": True,
        "job": {
            "id": job_id,
            "name": name,
            "owner": owner,
            "account": account,
            "partition": partition,
            "qos": qos,
            "state": state,
            "reason": reason,
            "exit_code": exit_code,
            "elapsed": elapsed,
            "time_limit": time_limit,
            "submit_time": submit_time,
            "start_time": start_time,
            "end_time": end_time,
            "node": node,
            "nodes": nodes_cnt,
            "gpus": gpus,
            "cpus": cpus,
            "alloc_mem_gb": alloc_mem_gb,
            "node_alloc_mem_gb": sacct_job["node_alloc_mem_gb"] if sacct_job else alloc_mem_gb,
            "max_rss_gb": sacct_job["max_rss_gb"] if sacct_job else None,
            "mem_efficiency_pct": sacct_job["mem_efficiency_pct"] if sacct_job else None,
            "cpu_efficiency_pct": sacct_job["cpu_efficiency_pct"] if sacct_job else None,
            "time_efficiency_pct": sacct_job["time_efficiency_pct"] if sacct_job else None,
            "gpu_hours": sacct_job["gpu_hours"] if sacct_job else 0.0,
            "diagnosis": sacct_job["diagnosis"] if sacct_job else ("active" if state in _ACTIVE_JOB_STATES else "healthy"),
            "work_dir": work_dir,
            "command": command,
            "source": "scontrol+sacct" if (sc_fields and sacct_job) else ("scontrol" if sc_fields else "sacct"),
            **({"mig_slices": mig_slices} if mig_slices else {}),
        },
        "stdout": {
            "path": out_path,
            "exists": out_meta.get("EXISTS") == "yes",
            "size_bytes": out_size,
            "updated_at": out_meta.get("MTIME", ""),
            "truncated": out_size > max_bytes or out_norm["truncated_lines"],
            "lines": out_norm["lines"],
            "total_lines": out_norm["total_lines"],
            "text": out_norm["text"],
        },
        "stderr": {
            "path": err_path,
            "merged": err_merged,
            "exists": False if err_merged else (err_meta.get("EXISTS") == "yes"),
            "size_bytes": 0 if err_merged else err_size,
            "updated_at": "" if err_merged else err_meta.get("MTIME", ""),
            "truncated": False if err_merged else (err_size > max_bytes or err_norm["truncated_lines"]),
            "lines": err_norm["lines"],
            "total_lines": err_norm["total_lines"],
            "text": err_norm["text"],
        },
    }
