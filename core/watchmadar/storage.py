"""Turn ``df`` output, cluster quota banners and home ``du`` scans into storage figures.

Pure functions and constants only; the background ``du`` scan and caches
live in :mod:`watchmadar.collector`. All GiB/TiB figures use binary IEC units
(1024-based) so they match ``df -h``, ``du -h`` and the cluster quota banner.
"""

from __future__ import annotations

import re

KIB = 1024
MIB = 1024 ** 2
GIB = 1024 ** 3
TIB = 1024 ** 4
PIB = 1024 ** 5

_IEC_MULTIPLIERS = {
    "": 1,
    "B": 1,
    "K": KIB,
    "M": MIB,
    "G": GIB,
    "T": TIB,
    "P": PIB,
}
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_IEC_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGTP]?)(?:i?B?)?\s*$", re.IGNORECASE)
_QUOTA_LINE_RE = re.compile(
    r"^(?P<kind>HPC Project:\s*(?P<project>\S+)|User Home)\s+disk usage:\s*"
    r"\[[^\]]*\]\s*(?P<pct>\d+(?:\.\d+)?)%\s*"
    r"\(\s*(?P<used>[0-9.]+[A-Za-z]*)\s+out of\s+(?P<limit>[0-9.]+[A-Za-z]*)\s*\)"
    r"(?:\s*\[over soft:\s*(?P<soft>[0-9.]+[A-Za-z]*)\])?"
    r"(?:\s*at\s+(?P<updated>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?))?\s*$"
)


def parse_iec_size_bytes(text: str) -> int | None:
    """Parse an IEC size string such as ``29.2G``, ``2.0T`` or ``512M`` into bytes."""
    match = _IEC_SIZE_RE.match(text or "")
    if not match:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    unit = (match.group(2) or "").upper()
    mult = _IEC_MULTIPLIERS.get(unit)
    if mult is None or value < 0:
        return None
    return round(value * mult)


def parse_disk_usage_banner(raw: str) -> dict:
    """Parse the output of Madar's ``user_disk_usage.sh`` quota banner.

    Returns ``{"home": dict | None, "projects": list[dict], "updated_at": str}``.
    """
    home: dict | None = None
    projects_by_name: dict[str, dict] = {}
    updated_at = ""

    for raw_line in (raw or "").splitlines():
        line = _ANSI_ESCAPE_RE.sub("", raw_line).strip()
        if not line:
            continue
        match = _QUOTA_LINE_RE.match(line)
        if not match:
            continue
        used_str = match.group("used").strip()
        limit_str = match.group("limit").strip()
        used_bytes = parse_iec_size_bytes(used_str)
        limit_bytes = parse_iec_size_bytes(limit_str)
        if used_bytes is None or limit_bytes is None or limit_bytes <= 0:
            continue
        pct = float(match.group("pct"))
        pct_val: int | float = int(pct) if pct.is_integer() else round(pct, 1)
        updated = (match.group("updated") or "").strip()
        if updated and not updated_at:
            updated_at = updated

        project_name = match.group("project")
        if project_name:
            soft_str = (match.group("soft") or "").strip()
            soft_bytes = parse_iec_size_bytes(soft_str) if soft_str else None
            projects_by_name[project_name] = {
                "name": project_name,
                "path": f"{PROJECT_FS_MOUNT}/{project_name}",
                "used_bytes": used_bytes,
                "quota_bytes": limit_bytes,
                "used_gb": round(used_bytes / GIB, 6),
                "quota_gb": round(limit_bytes / GIB, 6),
                "used_tb": round(used_bytes / TIB, 6),
                "quota_tb": round(limit_bytes / TIB, 6),
                "used_pct": pct_val,
                "used_label": used_str,
                "quota_label": limit_str,
                "soft_quota_bytes": soft_bytes,
                "soft_quota_tb": round(soft_bytes / TIB, 6) if soft_bytes is not None else None,
                "soft_quota_label": soft_str,
                "over_soft": soft_bytes is not None,
                "updated_at": updated,
            }
        else:
            home = {
                "used_bytes": used_bytes,
                "quota_bytes": limit_bytes,
                "used_gb": round(used_bytes / GIB, 6),
                "quota_gb": round(limit_bytes / GIB, 6),
                "used_tb": round(used_bytes / TIB, 6),
                "quota_tb": round(limit_bytes / TIB, 6),
                "used_pct": pct_val,
                "used_label": used_str,
                "quota_label": limit_str,
                "updated_at": updated,
            }

    projects = sorted(projects_by_name.values(), key=lambda item: (-float(item["used_pct"]), item["name"]))
    return {"home": home, "projects": projects, "updated_at": updated_at}


def parse_df_line(value: str, path: str) -> dict | None:
    parts = value.split()
    if len(parts) < 6:
        return None
    try:
        total_bytes = int(parts[2]) * KIB
        used_bytes = int(parts[3]) * KIB
        avail_bytes = int(parts[4]) * KIB
    except (ValueError, IndexError):
        return None
    return {
        "path": path,
        "mount": parts[-1],
        "used_bytes": used_bytes,
        "total_bytes": total_bytes,
        "avail_bytes": avail_bytes,
        "used_gb": round(used_bytes / GIB, 2),
        "total_gb": round(total_bytes / GIB, 2),
        "avail_gb": round(avail_bytes / GIB, 2),
        "used_tb": round(used_bytes / TIB, 3),
        "quota_tb": round(total_bytes / TIB, 3),
        "avail_tb": round(avail_bytes / TIB, 3),
        "kind": path.strip("/") or "root",
    }


USER_HOME_QUOTA_GB = 50.0
USER_HOME_QUOTA_TB = round(USER_HOME_QUOTA_GB / 1024.0, 6)
PROJECT_FS_MOUNT = "/dpc"
PROJECT_DEFAULT_QUOTA_TB = 2.0  # per project, from the Madar documentation


def build_project_storage(
    df_project: dict | None,
    dirs: list[str],
    quota_projects: list[dict] | None = None,
    quota_updated_at: str = "",
) -> dict | None:
    """Describe the shared project file system, or ``None`` if it is not mounted.

    When the cluster's ``user_disk_usage.sh`` banner is available, ``quotas``
    carries each project's real used/hard/soft quota from the OceanStor exporter.
    """
    quotas = list(quota_projects or [])
    if not df_project or df_project["mount"] != PROJECT_FS_MOUNT:
        if not quotas:
            return None
        return {
            "mount": PROJECT_FS_MOUNT,
            "dirs": sorted(set(dirs) | {q["path"] for q in quotas}),
            "default_quota_tb": PROJECT_DEFAULT_QUOTA_TB,
            "fs_used_tb": 0.0,
            "fs_total_tb": 0.0,
            "fs_avail_tb": 0.0,
            "fs_used_pct": 0.0,
            "quotas": quotas,
            "quota_updated_at": quota_updated_at,
        }
    total = df_project["total_bytes"]
    return {
        "mount": PROJECT_FS_MOUNT,
        "dirs": sorted(set(dirs)),
        "default_quota_tb": PROJECT_DEFAULT_QUOTA_TB,
        "fs_used_tb": df_project["used_tb"],
        "fs_total_tb": df_project["quota_tb"],
        "fs_avail_tb": df_project["avail_tb"],
        "fs_used_pct": round(df_project["used_bytes"] / total * 100, 1) if total else 0.0,
        "quotas": quotas,
        "quota_updated_at": quota_updated_at,
    }


def build_user_paths(
    home_used_gb: float,
    subdirs: list[dict],
    quota_gb: float = USER_HOME_QUOTA_GB,
    timed_out_dirs: list[str] | None = None,
) -> list[dict]:
    paths = []
    quota_tb = round(quota_gb / 1024.0, 6)
    timed_out = list(timed_out_dirs or [])
    top_items = subdirs[:5] if len(subdirs) > 6 else subdirs[:6]
    rest_items = subdirs[5:] if len(subdirs) > 6 else []
    for sub in top_items:
        quota_pct = round(min(sub["used_gb"] / max(quota_gb, 0.1) * 100.0, 100.0), 2)
        paths.append({
            "path": f"~/ {sub['name']}",
            "name": sub["name"],
            "used_gb": sub["used_gb"],
            "used_mb": sub["used_mb"],
            "quota_gb": quota_gb,
            "used_tb": round(sub["used_gb"] / 1024.0, 6),
            "quota_tb": quota_tb,
            "pct": quota_pct,
            "share_pct": sub["share_pct"],
            "kind": "subdir",
        })
    used_sum_gb = sum(item["used_gb"] for item in top_items)
    used_sum_pct = sum(item["share_pct"] for item in top_items)
    rest_items_gb = sum(item["used_gb"] for item in rest_items)
    unaccounted_gb = round(home_used_gb - used_sum_gb, 6)
    if rest_items or (subdirs and unaccounted_gb >= 0.05):
        rest_gb = max(unaccounted_gb, rest_items_gb)
        rest_share_pct = round(min(max(rest_gb / home_used_gb * 100.0, 0.1), 100.0), 1) if home_used_gb > 0 else max(round(100.0 - used_sum_pct, 1), 0.1)
        rest_quota_pct = round(min(rest_gb / max(quota_gb, 0.1) * 100.0, 100.0), 2)
        if timed_out and unaccounted_gb > rest_items_gb + 0.05:
            shown = ", ".join(timed_out[:2]) + ("…" if len(timed_out) > 2 else "")
            rest_path = f"未完成扫描与其他 ({shown})"
            rest_name = "未完成扫描与其他"
        else:
            rest_path = "其他目录与文件"
            rest_name = "其他"
        paths.append({
            "path": rest_path,
            "name": rest_name,
            "used_gb": rest_gb,
            "used_mb": round(rest_gb * 1024.0, 2),
            "quota_gb": quota_gb,
            "used_tb": round(rest_gb / 1024.0, 6),
            "quota_tb": quota_tb,
            "pct": rest_quota_pct,
            "share_pct": rest_share_pct,
            "kind": "subdir",
        })
    return paths
