"""Turn ``df`` output and the home-directory ``du`` scan into storage figures.

Pure functions and constants only; the background ``du`` scan and its cache
live in :mod:`watchmadar.collector`.
"""

from __future__ import annotations


def parse_df_line(value: str, path: str) -> dict | None:
    parts = value.split()
    if len(parts) < 6:
        return None
    try:
        total_bytes = int(parts[2]) * 1024
        used_bytes = int(parts[3]) * 1024
        avail_bytes = int(parts[4]) * 1024
    except (ValueError, IndexError):
        return None
    return {
        "path": path,
        "mount": parts[-1],
        "used_bytes": used_bytes,
        "total_bytes": total_bytes,
        "avail_bytes": avail_bytes,
        "used_gb": round(used_bytes / 1e9, 2),
        "total_gb": round(total_bytes / 1e9, 2),
        "avail_gb": round(avail_bytes / 1e9, 2),
        "used_tb": round(used_bytes / 1e12, 3),
        "quota_tb": round(total_bytes / 1e12, 3),
        "avail_tb": round(avail_bytes / 1e12, 3),
        "kind": path.strip("/") or "root",
    }


USER_HOME_QUOTA_GB = 50.0
USER_HOME_QUOTA_TB = USER_HOME_QUOTA_GB / 1000.0
PROJECT_FS_MOUNT = "/dpc"
PROJECT_DEFAULT_QUOTA_TB = 2.0  # per project, from the Madar documentation


def build_project_storage(df_project: dict | None, dirs: list[str]) -> dict | None:
    """Describe the shared project file system, or ``None`` if it is not mounted.

    Only file-system-wide numbers are available: the storage has no quota
    command for ordinary users, and ``du`` cannot read other members' files.
    """
    if not df_project or df_project["mount"] != PROJECT_FS_MOUNT:
        return None
    total = df_project["total_bytes"]
    return {
        "mount": PROJECT_FS_MOUNT,
        "dirs": sorted(set(dirs)),
        "default_quota_tb": PROJECT_DEFAULT_QUOTA_TB,
        "fs_used_tb": df_project["used_tb"],
        "fs_total_tb": df_project["quota_tb"],
        "fs_avail_tb": df_project["avail_tb"],
        "fs_used_pct": round(df_project["used_bytes"] / total * 100, 1) if total else 0.0,
    }


def build_user_paths(home_used_gb: float, subdirs: list[dict], quota_gb: float = USER_HOME_QUOTA_GB) -> list[dict]:
    paths = []
    quota_tb = round(quota_gb / 1000.0, 6)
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
            "used_tb": round(sub["used_gb"] / 1000, 6),
            "quota_tb": quota_tb,
            "pct": quota_pct,
            "share_pct": sub["share_pct"],
            "kind": "subdir",
        })
    if rest_items:
        used_sum_gb = sum(item["used_gb"] for item in top_items)
        used_sum_pct = sum(item["share_pct"] for item in top_items)
        rest_gb = max(round(home_used_gb - used_sum_gb, 6), sum(item["used_gb"] for item in rest_items))
        rest_share_pct = max(round(100.0 - used_sum_pct, 1), 0.1)
        rest_quota_pct = round(min(rest_gb / max(quota_gb, 0.1) * 100.0, 100.0), 2)
        paths.append({
            "path": "其他目录与文件",
            "name": "其他",
            "used_gb": rest_gb,
            "used_mb": round(rest_gb * 1000, 2),
            "quota_gb": quota_gb,
            "used_tb": round(rest_gb / 1000, 6),
            "quota_tb": quota_tb,
            "pct": rest_quota_pct,
            "share_pct": rest_share_pct,
            "kind": "subdir",
        })
    return paths
