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
PROJECT_SCAN_DIR_LIMIT = 30

_PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PROJECT_SUBDIR_PART_RE = re.compile(r"^[A-Za-z0-9._@+][A-Za-z0-9._@+ -]{0,127}$")


def is_valid_project_name(name: str) -> bool:
    """Return True if ``name`` is a safe single path component for ``/dpc/<name>``."""
    return bool(isinstance(name, str) and _PROJECT_NAME_RE.match(name))


def normalize_project_scan_path(raw: str) -> str | None:
    """Validate and normalize a user-added path under ``/dpc/<project>/<subdir...>``.

    Requires at least two components below ``/dpc`` so a scan never targets the
    entire shared ``/dpc`` filesystem or a whole project root. Rejects path
    traversal (``.`` / ``..``), control characters, and shell metacharacters.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > 256 or "\\" in text:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return None
    mount_prefix = PROJECT_FS_MOUNT.rstrip("/") + "/"
    if not text.startswith(mount_prefix):
        return None
    tail = text[len(mount_prefix) :].rstrip("/")
    if not tail:
        return None
    parts = tail.split("/")
    if len(parts) < 2 or len(parts) > 8:
        return None
    if not is_valid_project_name(parts[0]):
        return None
    for part in parts[1:]:
        if not part or part in (".", "..") or part != part.strip():
            return None
        if not _PROJECT_SUBDIR_PART_RE.match(part):
            return None
    return f"{PROJECT_FS_MOUNT}/{'/'.join(parts)}"


def project_name_from_path(path: str) -> str:
    """Return the project name component of a normalized ``/dpc/<project>/...`` path."""
    norm = normalize_project_scan_path(path)
    if not norm:
        return ""
    mount_prefix = PROJECT_FS_MOUNT.rstrip("/") + "/"
    return norm[len(mount_prefix) :].split("/", 1)[0]


def build_project_storage(
    df_project: dict | None,
    dirs: list[str],
    quota_projects: list[dict] | None = None,
    quota_updated_at: str = "",
    scan_dirs: list[str] | None = None,
    user_scans: dict[str, dict] | None = None,
) -> dict | None:
    """Describe the shared project file system, or ``None`` if it is not mounted.

    When the cluster's ``user_disk_usage.sh`` banner is available, ``quotas``
    carries each project's real used/hard/soft quota from the OceanStor exporter.
    ``scan_dirs`` holds the user's configured personal directories under ``/dpc``,
    and ``user_scans`` carries on-demand ``du`` results keyed by normalized path.
    """
    quotas = list(quota_projects or [])
    configured_dirs = list(scan_dirs or [])
    scans = dict(user_scans or {})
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
            "scan_dirs": configured_dirs,
            "user_scans": scans,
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
        "scan_dirs": configured_dirs,
        "user_scans": scans,
    }


def _parse_nonneg_kb(value: str) -> int:
    try:
        return max(int(float(value)), 0)
    except (ValueError, TypeError):
        return 0


def parse_project_du_output(
    raw: str,
    target_path: str,
    truncated: bool = False,
) -> dict:
    """Parse output of :func:`watchmadar.remote.build_project_du_command`.

    Returns a structured per-directory summary for a user-configured path under
    ``/dpc/<project>/<subdir...>``.
    """
    user_path = normalize_project_scan_path(target_path) or target_path.strip().rstrip("/")
    exists_flag = ""
    du_lines: list[str] = []
    in_dirs = False

    for line in (raw or "").splitlines():
        if line.strip() == "USER_DIRS|":
            in_dirs = True
            continue
        if in_dirs:
            if line.strip():
                du_lines.append(line.strip())
            continue
        key, _, value = line.partition("|")
        if key == "USER_PATH" and value.strip():
            user_path = value.strip().rstrip("/")
        elif key == "EXISTS" and value.strip():
            exists_flag = value.strip().lower()

    project_name = project_name_from_path(user_path)
    raw_subdirs: list[tuple[str, int]] = []
    timed_out_dirs: list[str] = []
    norm_base = user_path.rstrip("/")
    for dline in du_lines:
        parts = dline.split(None, 1)
        if len(parts) < 2:
            continue
        dpath = parts[1].strip().rstrip("/")
        if not dpath.startswith(norm_base + "/"):
            continue
        rel_name = dpath[len(norm_base) + 1 :]
        if not rel_name or "/" in rel_name:
            continue
        if parts[0] == "TIMEOUT":
            timed_out_dirs.append(rel_name)
            continue
        raw_subdirs.append((rel_name, _parse_nonneg_kb(parts[0])))

    raw_subdirs.sort(key=lambda item: (-item[1], item[0]))
    total_kb = sum(kb for _, kb in raw_subdirs)
    used_bytes = total_kb * KIB
    subdirs = []
    for name, kb in raw_subdirs[:10]:
        entry_bytes = kb * KIB
        share = round(kb / total_kb * 100.0, 1) if total_kb > 0 else 0.0
        subdirs.append({
            "name": name,
            "used_gb": round(entry_bytes / GIB, 6),
            "used_mb": round(entry_bytes / MIB, 2),
            "share_pct": min(share, 100.0),
        })
    other_items = raw_subdirs[10:]
    other_kb = sum(kb for _, kb in other_items)

    exists: bool | None
    error = ""
    if exists_flag == "yes":
        exists = True
    elif exists_flag == "no":
        exists = False
    elif exists_flag == "unreadable":
        exists = True
        error = "permission_denied"
    elif truncated and (in_dirs or raw_subdirs or timed_out_dirs):
        exists = True
    else:
        exists = None
        error = "timeout" if truncated else "scan_failed"

    return {
        "project": project_name,
        "path": user_path,
        "scanning": False,
        "scanned": True,
        "exists": exists,
        "used_gb": round(used_bytes / GIB, 6),
        "used_mb": round(used_bytes / MIB, 2),
        "used_tb": round(used_bytes / TIB, 6),
        "subdirs": subdirs,
        "subdir_count": len(raw_subdirs),
        "other_count": len(other_items),
        "other_gb": round(other_kb * KIB / GIB, 6),
        "timed_out_dirs": sorted(set(timed_out_dirs)),
        "truncated": bool(truncated),
        "error": error,
        "scanned_at": "",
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
            "path": f"~/{sub['name']}",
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
