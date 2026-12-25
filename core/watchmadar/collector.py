"""Collect cluster metrics over SSH and cache them for the HTTP layer.

One SSH round trip per refresh (see :mod:`watchmadar.remote`), parsed by
:mod:`watchmadar.slurm` and :mod:`watchmadar.storage`. On top of that:

* single flight: concurrent requests share one probe instead of piling up;
* stale-while-revalidate: a slightly old payload is served at once while a
  background probe refreshes it;
* a slow ``du`` scan of $HOME runs in the background at most every 30 min;
* partition / priority-config / QoS metadata is re-read every 10 minutes.

A failed probe returns a "disconnected" payload with the reason; there is
never any demo data.
"""

from __future__ import annotations

import gzip
import json
import subprocess
import threading
import time
from collections import deque
from datetime import datetime, timezone

from . import history_db, platforms, remote, settings
from .slurm import (
    build_cpu_payload,
    build_priority_payload,
    build_qos_payload,
    is_valid_job_id,
    parse_assoc_limits,
    parse_job_inspect,
    parse_jobs,
    parse_node_partitions,
    parse_nodes,
    parse_partitions,
    parse_priority_config,
    parse_sacct_history,
    parse_sprio,
    parse_sshare,
    split_jobs_by_kind,
    tag_job_ownership,
    to_int,
)
from .ssh import clean_login_name, reset_sessions, run_remote, transport_stats
from .storage import (
    GIB,
    KIB,
    MIB,
    PROJECT_FS_MOUNT,
    PROJECT_SCAN_DIR_LIMIT,
    TIB,
    USER_HOME_QUOTA_GB,
    USER_HOME_QUOTA_TB,
    build_project_storage,
    build_user_paths,
    normalize_project_scan_path,
    parse_df_line,
    parse_disk_usage_banner,
    parse_project_du_output,
    project_name_from_path,
)

_CACHE_LOCK = threading.Lock()
_PROBE_COND = threading.Condition()
_PROBE_IN_FLIGHT = False
_CACHE: dict = {"at": 0.0, "du_state": None, "payload": None, "json_bytes": b"", "gzip_bytes": b"", "swr_json": b"", "swr_gzip": b""}
_STATIC_SLURM_TTL = 600.0  # 10 minutes for partition/config/QoS/assoc metadata
_STATIC_SLURM_CACHE: dict = {"at": 0.0, "partitions": "", "prio_cfg": "", "qos": [], "my_qos": [], "assoc": ""}
_CACHE_TTL_CONNECTED = 50.0
_CACHE_TTL_DISCONNECTED = 8.0
_CACHE_STALE_TTL = 180.0
# Bumped when the connection settings change, so a probe that started
# before the change cannot store its (other account's) result.
_CACHE_GEN = 0
_UTIL_HISTORY_LIMIT = 24
_UTIL_HISTORY: deque[int] = deque(maxlen=_UTIL_HISTORY_LIMIT)


def _connected_cache_ttl() -> float:
    """Keep cache TTL shorter than the configured refresh interval (e.g. 15 s / 30 s)."""
    refresh_ms = settings.CURRENT.refresh_ms
    if refresh_ms > 0:
        return min(_CACHE_TTL_CONNECTED, max(refresh_ms / 1000.0 * 0.8, 5.0))
    return _CACHE_TTL_CONNECTED


def disconnected_payload(error: str = "") -> dict:
    return {
        "cluster": {
            "name": "Madar HPC",
            "status": "disconnected",
            "connected": False,
            "data_source": "disconnected",
            "data_error": error,
            "uptime": "—",
            "probe_ms": None,
            "util_history": [],
            "last_updated": None,
            "refresh_seconds": 10,
            "gpu_total": 0,
            "gpu_online": 0,
            "gpu_allocated": 0,
            "gpu_maintenance": 0,
            "gpu_restricted": 0,
            "gpu_idle": 0,
            "gpu_stranded": 0,
            "next_gpu_free_seconds": None,
            "gpu_utilization": 0,
            "active_jobs": 0,
            "queued_jobs": 0,
            "storage_used_tb": 0.0,
            "storage_total_tb": 0.0,
        },
        "nodes": [],
        "gpus": [],
        "jobs": [],
        "cpu": {"summary": {}, "partitions": [], "jobs": []},
        "storage": {
            "quota_tb": 0.0,
            "used_tb": 0.0,
            "paths": [],
            "users": [],
        },
        "priority": {
            "config": {},
            "summary": {},
            "user_accounts": [],
            "accounts": [],
            "queue_groups": [],
        },
    }


_DU_LOCK = threading.Lock()
_QUOTA_LOCK = threading.Lock()
_PROJECT_DU_LOCK = threading.Lock()
_PROJECT_DU_SEM = threading.Semaphore(1)
_QUOTA_TTL = 300.0  # OceanStor exporter refreshes every 5 minutes
_INIT_FS_CACHE: dict = {"initialized": False, "user": "", "home_path": "~", "df_home": None, "df_project": None, "project_dirs": [], "project": None}
_DU_CACHE: dict = {"at": 0.0, "home_kb": 0, "subdirs": [], "timed_out_dirs": [], "scanning": False}
_QUOTA_CACHE: dict = {"at": 0.0, "home": None, "projects": [], "updated_at": ""}
_PROJECT_DU_CACHE: dict[str, dict] = {}
_PROJECT_DU_VER = 0
_PROJECT_DU_TIMEOUT = 240  # 4 minutes overall cap per project scan
_DU_REFRESH_SECONDS = 1800  # 30 minutes
_DU_HYDRATED_SCOPE = ""
_HISTORY_LOCK = threading.Lock()
_HISTORY_COND = threading.Condition(_HISTORY_LOCK)
_HISTORY_IN_FLIGHT: set[int] = set()
_HISTORY_CACHE: dict[int, dict] = {}
_HISTORY_TTL = 60.0
_EVENTS_LOCK = threading.Lock()
_EVENT_SEQ = 0
_RECENT_EVENTS: deque[dict] = deque(maxlen=40)
_GPU_ALERT_COOLDOWN = 180.0
_DESKTOP_POLL_LOCK = threading.Lock()
_LAST_DESKTOP_POLL_AT = 0.0
_WATCH_STATE: dict = {
    "initialized": False,
    "user": "",
    "my_jobs": {},
    "prev_usable_idle": None,
    "last_gpu_alert_at": 0.0,
    "alerted_quotas": set(),
}
JOB_LIST_LIMIT = 300  # jobs sent to the browser, before own/group jobs are appended
# CPU jobs, per state: running ones alone can exceed JOB_LIST_LIMIT and would push out every pending job.
CPU_JOB_LIST_LIMIT = 500


def _hydrate_persisted_du() -> None:
    """Restore cached ``home_du`` / ``project_du`` from SQLite for the active scope."""
    global _DU_HYDRATED_SCOPE, _PROJECT_DU_VER
    scope = history_db.scope_key()
    with _CACHE_LOCK:
        if _DU_HYDRATED_SCOPE == scope:
            return
        _DU_HYDRATED_SCOPE = scope
        scan_dirs = list(settings.CURRENT.project_scan_dirs)

    home_snap = history_db.load_snapshot(scope, "home_du")
    if home_snap:
        hp = home_snap["payload"]
        with _DU_LOCK:
            if _DU_CACHE["at"] == 0.0 and not _DU_CACHE["subdirs"] and not _DU_CACHE["scanning"]:
                _DU_CACHE.update({
                    "home_kb": int(hp.get("home_kb") or 0),
                    "subdirs": [dict(item) for item in hp.get("subdirs") or []],
                    "timed_out_dirs": list(hp.get("timed_out_dirs") or []),
                })

    if scan_dirs:
        allowed = set(scan_dirs)
        proj_snaps = history_db.load_snapshots_by_kind(scope, "project_du")
        restored = 0
        with _PROJECT_DU_LOCK:
            for item in proj_snaps:
                path = item["subkey"]
                if path not in allowed or path in _PROJECT_DU_CACHE:
                    continue
                entry = _copy_project_scan(item["payload"])
                entry["scanning"] = False
                _PROJECT_DU_CACHE[path] = entry
                restored += 1
            if restored:
                _PROJECT_DU_VER += 1


def _parse_and_store_du(raw: str, fallback_home: str = "~") -> None:
    home_path = fallback_home
    du_lines: list[str] = []
    in_dirs = False

    for line in raw.splitlines():
        if line.strip() == "HOME_DIRS|":
            in_dirs = True
            continue
        if in_dirs:
            if line.strip():
                du_lines.append(line.strip())
            continue
        key, _, value = line.partition("|")
        if key == "HOME_PATH":
            home_path = value.strip() or home_path

    raw_subdirs: list[tuple[str, int]] = []
    timed_out_dirs: list[str] = []
    norm_home = home_path.rstrip("/")
    for dline in du_lines:
        parts = dline.split(None, 1)
        if len(parts) < 2:
            continue
        dpath = parts[1].strip().rstrip("/")
        if not dpath.startswith(norm_home + "/"):
            continue
        rel_name = dpath[len(norm_home) + 1 :]
        if not rel_name or "/" in rel_name:
            continue
        if parts[0] == "TIMEOUT":
            timed_out_dirs.append(rel_name)
            continue
        kb = to_int(parts[0])
        raw_subdirs.append((rel_name, kb))

    raw_subdirs.sort(key=lambda item: item[1], reverse=True)
    home_kb = sum(kb for _, kb in raw_subdirs)

    subdirs = []
    for name, kb in raw_subdirs[:10]:
        used_bytes = kb * KIB
        share = round(kb / home_kb * 100, 1) if home_kb > 0 else 0.0
        subdirs.append({
            "name": name,
            "used_gb": round(used_bytes / GIB, 6),
            "used_mb": round(used_bytes / MIB, 2),
            "share_pct": min(share, 100.0),
        })

    timed_out_sorted = sorted(set(timed_out_dirs))
    persisted_home: dict | None = None
    with _DU_LOCK:
        _DU_CACHE.update({
            "at": time.monotonic(),
            "home_kb": home_kb if (home_kb > 0 or not _DU_CACHE["home_kb"]) else _DU_CACHE["home_kb"],
            "subdirs": subdirs if (subdirs or not _DU_CACHE["subdirs"]) else _DU_CACHE["subdirs"],
            "timed_out_dirs": timed_out_sorted,
            "scanning": False,
        })
        if _DU_CACHE["home_kb"] > 0 or _DU_CACHE["subdirs"]:
            persisted_home = {
                "home_kb": _DU_CACHE["home_kb"],
                "subdirs": [dict(item) for item in _DU_CACHE["subdirs"]],
                "timed_out_dirs": list(_DU_CACHE["timed_out_dirs"]),
            }
    if persisted_home is not None:
        history_db.save_snapshot(history_db.scope_key(), "home_du", persisted_home)


def _snapshot_quota_state() -> tuple[dict | None, list[dict], str]:
    with _QUOTA_LOCK:
        home = dict(_QUOTA_CACHE["home"]) if _QUOTA_CACHE["home"] else None
        projects = [dict(p) for p in _QUOTA_CACHE["projects"]]
        updated_at = _QUOTA_CACHE["updated_at"]
    return home, projects, updated_at


def _copy_project_scan(entry: dict) -> dict:
    copied = dict(entry)
    copied["subdirs"] = [dict(item) for item in entry.get("subdirs") or []]
    copied["timed_out_dirs"] = list(entry.get("timed_out_dirs") or [])
    return copied


def _snapshot_project_scans(allowed_paths: list[str] | None = None) -> dict[str, dict]:
    allowed = set(allowed_paths) if allowed_paths is not None else None
    with _PROJECT_DU_LOCK:
        return {
            path: _copy_project_scan(entry)
            for path, entry in _PROJECT_DU_CACHE.items()
            if allowed is None or path in allowed
        }


def _project_scan_error_entry(target_path: str, error: str, truncated: bool = False) -> dict:
    return {
        "project": project_name_from_path(target_path),
        "path": target_path,
        "scanning": False,
        "scanned": True,
        "exists": None,
        "used_gb": 0.0,
        "used_mb": 0.0,
        "used_tb": 0.0,
        "subdirs": [],
        "subdir_count": 0,
        "other_count": 0,
        "other_gb": 0.0,
        "timed_out_dirs": [],
        "truncated": bool(truncated),
        "error": error,
        "scanned_at": datetime.now(timezone.utc).isoformat(),
    }


def add_project_scan_dir(raw_path: str) -> dict:
    """Validate and persist a user-added ``/dpc/<project>/<subdir...>`` scan directory."""
    global _PROJECT_DU_VER
    norm = normalize_project_scan_path(raw_path)
    if not norm:
        return {"ok": False, "error": "Directory must be under /dpc/<project>/<subdir>"}

    with _CACHE_LOCK:
        current = list(settings.CURRENT.project_scan_dirs)
        if norm not in current:
            if len(current) >= PROJECT_SCAN_DIR_LIMIT:
                return {"ok": False, "error": f"At most {PROJECT_SCAN_DIR_LIMIT} directories can be added"}
            settings.CURRENT.project_scan_dirs = [*current, norm]
            save_error = settings.save_settings()
        else:
            save_error = ""
        scan_dirs = list(settings.CURRENT.project_scan_dirs)

    with _PROJECT_DU_LOCK:
        _PROJECT_DU_VER += 1
        user_scans = {
            path: _copy_project_scan(entry)
            for path, entry in _PROJECT_DU_CACHE.items()
            if path in scan_dirs
        }
    return {
        "ok": True,
        "path": norm,
        "scan_dirs": scan_dirs,
        "user_scans": user_scans,
        "saved": not save_error,
        "save_error": save_error,
    }


def remove_project_scan_dir(raw_path: str) -> dict:
    """Remove a user-configured project scan directory and drop its cached scan."""
    global _PROJECT_DU_VER
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {"ok": False, "error": "Directory path is required"}
    target = normalize_project_scan_path(raw_path) or raw_path.strip().rstrip("/")

    with _CACHE_LOCK:
        current = list(settings.CURRENT.project_scan_dirs)
        updated = [item for item in current if item != target]
        if len(updated) != len(current):
            settings.CURRENT.project_scan_dirs = updated
            save_error = settings.save_settings()
        else:
            save_error = ""
        scan_dirs = list(settings.CURRENT.project_scan_dirs)

    with _PROJECT_DU_LOCK:
        _PROJECT_DU_CACHE.pop(target, None)
        _PROJECT_DU_VER += 1
        user_scans = {
            path: _copy_project_scan(entry)
            for path, entry in _PROJECT_DU_CACHE.items()
            if path in scan_dirs
        }
    history_db.delete_snapshot(history_db.scope_key(), "project_du", subkey=target)
    return {
        "ok": True,
        "path": target,
        "scan_dirs": scan_dirs,
        "user_scans": user_scans,
        "saved": not save_error,
        "save_error": save_error,
    }


def trigger_project_du_scan(target: str = "all") -> dict:
    """Start an on-demand background ``du`` scan for user-added ``/dpc/...`` directories.

    Never runs automatically; invoked explicitly from the storage page. Multiple
    directories serialize through ``_PROJECT_DU_SEM`` to stay gentle on ``/dpc``.
    """
    global _PROJECT_DU_VER
    with _CACHE_LOCK:
        connected = bool(_CACHE["payload"] and _CACHE["payload"].get("cluster", {}).get("connected"))
        scan_dirs = list(settings.CURRENT.project_scan_dirs)
        gen = _CACHE_GEN
    if not connected:
        return {"ok": False, "error": "Not connected to cluster"}
    if not scan_dirs:
        return {"ok": False, "error": "No project directories added yet"}

    req = (target or "all").strip()
    if req in ("", "all"):
        targets = list(scan_dirs)
    else:
        norm = normalize_project_scan_path(req)
        if not norm or norm not in scan_dirs:
            return {"ok": False, "error": f"Directory not configured: {req}"}
        targets = [norm]

    to_scan: list[str] = []
    with _PROJECT_DU_LOCK:
        for path in targets:
            prev = _PROJECT_DU_CACHE.get(path)
            if prev and prev.get("scanning"):
                continue
            if prev:
                pending = _copy_project_scan(prev)
                pending["scanning"] = True
                pending["error"] = ""
            else:
                pending = {
                    "project": project_name_from_path(path),
                    "path": path,
                    "scanning": True,
                    "scanned": False,
                    "exists": None,
                    "used_gb": 0.0,
                    "used_mb": 0.0,
                    "used_tb": 0.0,
                    "subdirs": [],
                    "subdir_count": 0,
                    "other_count": 0,
                    "other_gb": 0.0,
                    "timed_out_dirs": [],
                    "truncated": False,
                    "error": "",
                    "scanned_at": "",
                }
            _PROJECT_DU_CACHE[path] = pending
            to_scan.append(path)
        if to_scan:
            _PROJECT_DU_VER += 1
        user_scans = {
            path: _copy_project_scan(entry)
            for path, entry in _PROJECT_DU_CACHE.items()
            if path in scan_dirs
        }

    if to_scan:
        def _worker():
            global _PROJECT_DU_VER
            for path in to_scan:
                with _PROJECT_DU_SEM:
                    with _CACHE_LOCK:
                        if gen != _CACHE_GEN or path not in settings.CURRENT.project_scan_dirs:
                            continue
                    cmd = remote.build_project_du_command(path)
                    try:
                        raw = run_remote(cmd, timeout=_PROJECT_DU_TIMEOUT, persistent=False)
                        parsed = parse_project_du_output(raw, target_path=path, truncated=False)
                    except subprocess.TimeoutExpired as exc:
                        partial = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
                        if partial.strip():
                            parsed = parse_project_du_output(partial, target_path=path, truncated=True)
                        else:
                            parsed = _project_scan_error_entry(path, "timeout", truncated=True)
                    except Exception as exc:
                        print(f"[madar-dashboard] project du scan failed ({path}): {exc}")
                        parsed = _project_scan_error_entry(path, "scan_failed", truncated=False)
                    parsed["scanned_at"] = datetime.now(timezone.utc).isoformat()
                    with _CACHE_LOCK:
                        if gen != _CACHE_GEN or path not in settings.CURRENT.project_scan_dirs:
                            continue
                        scope = history_db.scope_key()
                    with _PROJECT_DU_LOCK:
                        _PROJECT_DU_CACHE[path] = parsed
                        _PROJECT_DU_VER += 1
                    history_db.save_snapshot(scope, "project_du", parsed, subkey=path)
                    if parsed.get("exists") is not False and not parsed.get("error"):
                        history_db.record_project_dir_sample(scope, path, float(parsed.get("used_gb") or 0.0))

        threading.Thread(target=_worker, daemon=True).start()

    return {"ok": True, "paths": targets, "scan_dirs": scan_dirs, "user_scans": user_scans}


def _build_storage_with_du(storage: dict) -> dict:
    with _DU_LOCK:
        home_kb = _DU_CACHE["home_kb"]
        raw_subdirs = [dict(item) for item in _DU_CACHE["subdirs"]]
        timed_out_dirs = list(_DU_CACHE["timed_out_dirs"])
        scanning = _DU_CACHE["scanning"]
    quota_home, quota_projects, quota_updated_at = _snapshot_quota_state()
    scan_dirs = list(settings.CURRENT.project_scan_dirs)
    project_scans = _snapshot_project_scans(scan_dirs)

    du_used_bytes = home_kb * KIB
    du_used_gb = round(du_used_bytes / GIB, 6)
    if quota_home:
        home_used_gb = quota_home["used_gb"]
        home_used_tb = quota_home["used_tb"]
        home_quota_gb = quota_home["quota_gb"]
        home_quota_tb = quota_home["quota_tb"]
        quota_source = "cluster_quota"
        home_updated_at = quota_home.get("updated_at") or quota_updated_at
    else:
        home_used_gb = du_used_gb
        home_used_tb = round(du_used_bytes / TIB, 6)
        home_quota_gb = USER_HOME_QUOTA_GB
        home_quota_tb = USER_HOME_QUOTA_TB
        quota_source = "du"
        home_updated_at = ""

    share_denom = max(home_used_gb, du_used_gb)
    subdirs = []
    for item in raw_subdirs:
        share = round(min(item["used_gb"] / share_denom * 100.0, 100.0), 1) if share_denom > 0 else 0.0
        subdirs.append({**item, "share_pct": share})

    updated = dict(storage)
    updated["scanning"] = scanning
    updated["home_used_gb"] = home_used_gb
    updated["home_used_tb"] = home_used_tb
    updated["du_used_gb"] = du_used_gb
    updated["home_quota_gb"] = home_quota_gb
    updated["home_avail_gb"] = max(round(home_quota_gb - home_used_gb, 6), 0.0)
    updated["quota_source"] = quota_source
    updated["quota_updated_at"] = home_updated_at
    updated["timed_out_dirs"] = timed_out_dirs
    updated["used_tb"] = home_used_tb
    updated["quota_tb"] = home_quota_tb
    updated["subdirs"] = subdirs
    updated["paths"] = build_user_paths(home_used_gb, subdirs, home_quota_gb, timed_out_dirs=timed_out_dirs)
    if _INIT_FS_CACHE["initialized"] and (_INIT_FS_CACHE.get("df_project") is not None or quota_projects):
        df_project = _INIT_FS_CACHE.get("df_project")
        project_dirs = list(_INIT_FS_CACHE.get("project_dirs") or [])
        updated["project"] = build_project_storage(
            df_project,
            project_dirs,
            quota_projects,
            quota_updated_at,
            scan_dirs=scan_dirs,
            user_scans=project_scans,
        )
    elif quota_projects and updated.get("project") is None:
        updated["project"] = build_project_storage(
            None, [], quota_projects, quota_updated_at, scan_dirs=scan_dirs, user_scans=project_scans
        )
    elif isinstance(updated.get("project"), dict):
        updated["project"] = {**updated["project"], "scan_dirs": scan_dirs, "user_scans": project_scans}
    user = updated.get("user", "")
    updated["users"] = [{
        "user": user,
        "used_tb": home_used_tb,
        "used_gb": home_used_gb,
        "quota_tb": home_quota_tb,
        "files": 0,
    }]
    return updated


def _sync_du_into_payload(payload: dict) -> dict:
    """Return a copy of ``payload`` synced with the latest ``_DU_CACHE``."""
    if not payload or not payload.get("cluster", {}).get("connected"):
        return payload
    storage = payload.get("storage")
    if not storage:
        return payload
    new_storage = _build_storage_with_du(storage)
    new_cluster = dict(payload["cluster"])
    new_cluster["storage_used_tb"] = new_storage["used_tb"]
    new_cluster["storage_total_tb"] = new_storage["quota_tb"]
    return {**payload, "cluster": new_cluster, "storage": new_storage}


def _trigger_du_scan(home_path: str = "~", force: bool = False) -> None:
    with _DU_LOCK:
        if _DU_CACHE["scanning"]:
            return
        age = time.monotonic() - _DU_CACHE["at"]
        if not force and _DU_CACHE["at"] > 0 and age < _DU_REFRESH_SECONDS:
            return
        _DU_CACHE["scanning"] = True

    def _worker():
        time.sleep(1.0)
        try:
            raw = run_remote(remote.DU_COMMAND, timeout=160, persistent=False)
            _parse_and_store_du(raw, fallback_home=home_path)
        except subprocess.TimeoutExpired as exc:
            partial = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            if partial.strip():
                _parse_and_store_du(partial, fallback_home=home_path)
            else:
                with _DU_LOCK:
                    _DU_CACHE["scanning"] = False
        except Exception as exc:
            print(f"[madar-dashboard] background du scan failed: {exc}")
            with _DU_LOCK:
                _DU_CACHE["scanning"] = False

    threading.Thread(target=_worker, daemon=True).start()


def _store_quota_banner(raw: str) -> None:
    parsed = parse_disk_usage_banner(raw)
    has_data = bool(parsed["home"] or parsed["projects"])
    with _QUOTA_LOCK:
        if has_data:
            _QUOTA_CACHE.update({
                "at": time.monotonic(),
                "home": parsed["home"],
                "projects": parsed["projects"],
                "updated_at": parsed["updated_at"],
            })
        elif _QUOTA_CACHE["home"] is None and not _QUOTA_CACHE["projects"]:
            # Cluster has no quota banner script; avoid probing it on every refresh.
            _QUOTA_CACHE["at"] = time.monotonic()


def _collect_storage(raw: str | None = None, quota_raw: str | None = None, force_du: bool = False) -> dict:
    _hydrate_persisted_du()
    if quota_raw is not None:
        _store_quota_banner(quota_raw)

    if raw:
        user = _INIT_FS_CACHE["user"]
        home_path = _INIT_FS_CACHE["home_path"]
        df_home = _INIT_FS_CACHE["df_home"]
        df_project = None
        project_dirs: list[str] = []
        for line in raw.splitlines():
            key, _, value = line.partition("|")
            if key == "USER":
                user = clean_login_name(value) or user
            elif key == "HOME_PATH":
                home_path = value.strip() or home_path
            elif key == "DF_HOME":
                df_home = parse_df_line(value, home_path)
            elif key == "DF_PROJECT":
                df_project = parse_df_line(value, PROJECT_FS_MOUNT)
            elif key == "PROJECT_DIR" and value.strip():
                project_dirs.append(value.strip())
        # Last resort: the login name we connected with, when one is configured.
        user = user or clean_login_name(settings.CURRENT.ssh_user)
        if df_home:
            _, quota_projects, quota_updated_at = _snapshot_quota_state()
            scan_dirs = list(settings.CURRENT.project_scan_dirs)
            _INIT_FS_CACHE.update({
                "initialized": True,
                "user": user,
                "home_path": home_path,
                "df_home": df_home,
                "df_project": df_project,
                "project_dirs": list(project_dirs),
                "project": build_project_storage(
                    df_project,
                    project_dirs,
                    quota_projects,
                    quota_updated_at,
                    scan_dirs=scan_dirs,
                    user_scans=_snapshot_project_scans(scan_dirs),
                ),
            })

    if not _INIT_FS_CACHE["initialized"] or not _INIT_FS_CACHE["df_home"]:
        raise RuntimeError("filesystem statistics for $HOME were empty")

    user = _INIT_FS_CACHE["user"]
    home_path = _INIT_FS_CACHE["home_path"]
    df_home = _INIT_FS_CACHE["df_home"]

    _trigger_du_scan(home_path=home_path, force=force_du)

    base_storage = {
        "user": user,
        "home_path": home_path,
        "mount": df_home["mount"],
        "fs_used_gb": df_home["used_gb"],
        "fs_total_gb": df_home["total_gb"],
        "fs_avail_gb": df_home["avail_gb"],
        "fs_used_tb": df_home["used_tb"],
        "fs_total_tb": df_home["quota_tb"],
        "fs_avail_tb": df_home["avail_tb"],
        "project": _INIT_FS_CACHE["project"],
    }
    return _build_storage_with_du(base_storage)


def _collect_ssh_metrics(force_du: bool = False, force_static: bool = False) -> dict:
    # Re-probe while the login name is still unknown, so a transient failure heals.
    with _CACHE_LOCK:
        need_init_fs = not _INIT_FS_CACHE["initialized"] or not _INIT_FS_CACHE["user"]
        static_age = time.monotonic() - _STATIC_SLURM_CACHE["at"]
        need_static = force_static or _STATIC_SLURM_CACHE["at"] == 0.0 or static_age >= _STATIC_SLURM_TTL
        cached_partitions = _STATIC_SLURM_CACHE["partitions"]
        cached_prio_cfg = _STATIC_SLURM_CACHE["prio_cfg"]
        cached_qos = list(_STATIC_SLURM_CACHE["qos"])
        cached_my_qos = list(_STATIC_SLURM_CACHE["my_qos"])
        cached_assoc = _STATIC_SLURM_CACHE["assoc"]
    with _QUOTA_LOCK:
        quota_age = time.monotonic() - _QUOTA_CACHE["at"]
        need_quota = force_du or force_static or need_init_fs or _QUOTA_CACHE["at"] == 0.0 or quota_age >= _QUOTA_TTL

    probe_command = remote.build_probe_command(
        need_static=need_static,
        need_init_fs=need_init_fs,
        need_quota=need_quota,
    )

    probe_started = time.monotonic()
    raw = run_remote(probe_command, timeout=max(settings.CURRENT.ssh_timeout, 20))
    probe_ms = max(round((time.monotonic() - probe_started) * 1000), 1)
    sections = remote.split_sections(raw)

    if need_static:
        partitions_raw = "\n".join(sections["partitions"])
        prio_cfg_raw = "\n".join(sections["prio_cfg"])
        qos_lines = sections["qos"]
        my_qos_lines = sections["my_qos"]
        assoc_raw = "\n".join(sections["assoc"])
    else:
        partitions_raw = cached_partitions
        prio_cfg_raw = cached_prio_cfg
        qos_lines = cached_qos
        my_qos_lines = cached_my_qos
        assoc_raw = cached_assoc

    nodes_raw = "\n".join(sections["nodes"])
    queue_raw = "\n".join(sections["queue"])
    sprio_raw = "\n".join(sections["sprio"])
    sshare_raw = "\n".join(sections["sshare"])
    storage_raw = "\n".join(sections["storage"]) if need_init_fs else None
    quota_raw = "\n".join(sections["quota"]) if need_quota else None

    partitions_map = parse_partitions(partitions_raw)
    prio_config = parse_priority_config(prio_cfg_raw)
    weights = prio_config["weights"]
    sprio_map = parse_sprio(sprio_raw)
    accounts_share, user_rows = parse_sshare(
        sshare_raw,
        weight_fairshare=weights["fairshare"],
        weight_partition=weights["partition"],
    )
    all_jobs = parse_jobs(queue_raw, sprio_map=sprio_map, accounts_share=accounts_share, weights=weights)
    all_jobs.sort(key=lambda j: (0 if j["status"] == "RUNNING" else 1, -j.get("priority", 0), j["id"]))
    # Everything below except the "cpu" payload is about the GPU partitions only.
    node_partitions = parse_node_partitions(nodes_raw)
    gpu_jobs, cpu_jobs = split_jobs_by_kind(all_jobs, node_partitions)
    active_jobs = sum(1 for job in gpu_jobs if job["status"] == "RUNNING")
    queued_jobs = sum(1 for job in gpu_jobs if job["status"] in {"PENDING", "CONFIGURING"})
    nodes, gpus = parse_nodes(nodes_raw, gpu_jobs, partitions_map)
    if not nodes:
        raise RuntimeError("no GPU nodes were returned by Slurm")
    if need_static:
        with _CACHE_LOCK:
            _STATIC_SLURM_CACHE.update({
                "at": time.monotonic(),
                "partitions": partitions_raw,
                "prio_cfg": prio_cfg_raw,
                "qos": list(qos_lines),
                "my_qos": list(my_qos_lines),
                "assoc": assoc_raw,
            })
    storage = _collect_storage(storage_raw, quota_raw=quota_raw, force_du=force_du)
    priority_payload = build_priority_payload(
        config=prio_config,
        all_jobs=gpu_jobs,
        accounts_share=accounts_share,
        user_rows=user_rows,
        ssh_user=storage.get("user", ""),
        partitions_map=partitions_map,
        assoc_limits=parse_assoc_limits(assoc_raw),
    )
    priority_payload["qos"] = build_qos_payload(qos_lines, my_qos_lines, sections["my_jobs"])
    # Cap the payload, but never drop the user's own or their group's jobs:
    # low-priority pending jobs sort past the cap on a busy queue.
    jobs = gpu_jobs[:JOB_LIST_LIMIT] + [
        job for job in gpu_jobs[JOB_LIST_LIMIT:] if job.get("is_mine") or job.get("is_group")
    ]
    group = priority_payload["group"]
    tag_job_ownership(
        cpu_jobs,
        storage.get("user", ""),
        set(group["accounts"]),
        {member["user"] for member in group["members"]},
    )
    cpu_payload = build_cpu_payload(cpu_jobs, node_partitions, partitions_map, CPU_JOB_LIST_LIMIT)
    total_gpus = sum(node["total"] for node in nodes)
    allocated_gpus = sum(min(node["allocated"], node["total"]) for node in nodes)
    maintenance_gpus = sum(1 for gpu in gpus if gpu["status"] == "maintenance" and gpu.get("substatus") != "restricted")
    restricted_gpus = sum(1 for gpu in gpus if gpu["status"] == "maintenance" and gpu.get("substatus") == "restricted")
    unavailable_gpus = maintenance_gpus + restricted_gpus
    idle_gpus = sum(1 for gpu in gpus if gpu["status"] == "idle")
    stranded_gpus = min(sum(node.get("stranded_gpus", 0) for node in nodes), idle_gpus)
    online_gpus = max(total_gpus - unavailable_gpus, 0)
    free_etas = [node["next_free_seconds"] for node in nodes if node.get("next_free_seconds") is not None]
    next_gpu_free_seconds = min(free_etas) if free_etas else None
    maintenance_nodes = [
        {"name": node["name"], "state": node["state"], "mode": node["mode"], "reason": node["reason"]}
        for node in nodes
        if node["mode"] in {"down", "drain", "reserved", "restricted"}
    ]
    gpu_utilization = round(allocated_gpus / online_gpus * 100) if online_gpus else 0
    with _CACHE_LOCK:
        _UTIL_HISTORY.append(gpu_utilization)
        util_history = list(_UTIL_HISTORY)
    return {
        "cluster": {
            "name": "Madar HPC",
            "status": "healthy",
            "connected": True,
            "data_source": "ssh",
            "metric_mode": "slurm_allocation",
            "metric_note": "GPU 占用来自 Slurm 分配；登录节点不允许直接读取计算节点 NVML。",
            "uptime": "—",
            "probe_ms": probe_ms,
            "util_history": util_history,
            "last_updated": datetime.now(timezone.utc).isoformat(),
            "refresh_seconds": 60,
            "gpu_total": total_gpus,
            "gpu_online": online_gpus,
            "gpu_allocated": allocated_gpus,
            "gpu_maintenance": maintenance_gpus,
            "gpu_restricted": restricted_gpus,
            "gpu_idle": idle_gpus,
            "gpu_stranded": stranded_gpus,
            "next_gpu_free_seconds": next_gpu_free_seconds,
            "maintenance_nodes": maintenance_nodes,
            "gpu_utilization": gpu_utilization,
            "active_jobs": active_jobs,
            "queued_jobs": queued_jobs,
            "storage_used_tb": storage["used_tb"],
            "storage_total_tb": storage["quota_tb"],
        },
        "nodes": nodes,
        "gpus": gpus,
        "jobs": jobs,
        "cpu": cpu_payload,
        "storage": storage,
        "priority": priority_payload,
    }


def update_settings(data: dict) -> dict:
    global _CACHE_GEN, _PROJECT_DU_VER, _DU_HYDRATED_SCOPE
    with _CACHE_LOCK:
        before = settings.connection_key()
        before_scan_dirs = list(settings.CURRENT.project_scan_dirs)
        settings.apply_settings(data)
        connection_changed = settings.connection_key() != before
        scan_dirs_changed = settings.CURRENT.project_scan_dirs != before_scan_dirs
        current_scan_dirs = list(settings.CURRENT.project_scan_dirs)
        if connection_changed:
            _CACHE_GEN += 1
            _CACHE.update({
                "at": 0.0, "du_state": None, "payload": None,
                "json_bytes": b"", "gzip_bytes": b"", "swr_json": b"", "swr_gzip": b"",
            })
            _STATIC_SLURM_CACHE.update({"at": 0.0, "partitions": "", "prio_cfg": "", "qos": [], "my_qos": [], "assoc": ""})
            _INIT_FS_CACHE.update({"initialized": False, "user": "", "home_path": "~", "df_home": None, "df_project": None, "project_dirs": [], "project": None})
            _UTIL_HISTORY.clear()
        save_error = settings.save_settings()
    if connection_changed:
        reset_sessions()
        with _CACHE_LOCK:
            _DU_HYDRATED_SCOPE = ""
        with _DU_LOCK:
            _DU_CACHE.update({"at": 0.0, "home_kb": 0, "subdirs": [], "timed_out_dirs": [], "scanning": False})
        with _QUOTA_LOCK:
            _QUOTA_CACHE.update({"at": 0.0, "home": None, "projects": [], "updated_at": ""})
        with _PROJECT_DU_LOCK:
            _PROJECT_DU_CACHE.clear()
            _PROJECT_DU_VER += 1
        with _HISTORY_LOCK:
            _HISTORY_CACHE.clear()
        with _EVENTS_LOCK:
            _RECENT_EVENTS.clear()
            _WATCH_STATE.update({
                "initialized": False,
                "user": "",
                "my_jobs": {},
                "prev_usable_idle": None,
                "last_gpu_alert_at": 0.0,
                "alerted_quotas": set(),
            })
    elif scan_dirs_changed:
        allowed = set(current_scan_dirs)
        with _PROJECT_DU_LOCK:
            for stale_path in [p for p in _PROJECT_DU_CACHE if p not in allowed]:
                _PROJECT_DU_CACHE.pop(stale_path, None)
            _PROJECT_DU_VER += 1
    return {**settings.get_settings(), "saved": not save_error, "save_error": save_error}


def _encode_payload(payload: dict) -> tuple[bytes, bytes]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return raw, gzip.compress(raw, compresslevel=5)


def _current_du_state() -> tuple[float, bool, int]:
    with _DU_LOCK:
        du_at = float(_DU_CACHE["at"])
        du_scanning = bool(_DU_CACHE["scanning"])
    with _PROJECT_DU_LOCK:
        proj_ver = _PROJECT_DU_VER
    return (du_at, du_scanning, proj_ver)


def _store_cache_locked(payload: dict, du_state: tuple[float, bool, int], gen: int) -> None:
    if gen != _CACHE_GEN:
        return
    json_bytes, gzip_bytes = _encode_payload(payload)
    _CACHE.update({
        "at": time.monotonic(),
        "du_state": du_state,
        "payload": payload,
        "json_bytes": json_bytes,
        "gzip_bytes": gzip_bytes,
        "swr_json": b"",
        "swr_gzip": b"",
    })


def _sync_cache_du_locked() -> None:
    payload = _CACHE["payload"]
    if payload is None or not payload.get("cluster", {}).get("connected"):
        return
    du_state = _current_du_state()
    if du_state == _CACHE["du_state"]:
        return
    updated = _sync_du_into_payload(payload)
    json_bytes, gzip_bytes = _encode_payload(updated)
    _CACHE.update({
        "du_state": du_state,
        "payload": updated,
        "json_bytes": json_bytes,
        "gzip_bytes": gzip_bytes,
        "swr_json": b"",
        "swr_gzip": b"",
    })


def _run_probe_singleflight(force_du: bool = False, force_static: bool = False) -> dict:
    """Execute one SSH probe at a time without holding ``_CACHE_LOCK`` across I/O."""
    global _PROBE_IN_FLIGHT
    with _PROBE_COND:
        if _PROBE_IN_FLIGHT:
            while _PROBE_IN_FLIGHT:
                _PROBE_COND.wait()
            with _CACHE_LOCK:
                if _CACHE["payload"] is not None:
                    _sync_cache_du_locked()
                    return _CACHE["payload"]
        _PROBE_IN_FLIGHT = True

    try:
        with _CACHE_LOCK:
            gen = _CACHE_GEN
        du_state_before = _current_du_state()
        try:
            payload = _collect_ssh_metrics(force_du=force_du, force_static=force_static)
        except subprocess.TimeoutExpired as exc:
            secs = f"{exc.timeout:g}s" if exc.timeout else "timeout"
            payload = disconnected_payload(f"SSH probe timed out after {secs}")
            print(f"[madar-dashboard] SSH probe timed out after {secs}")
        except (OSError, json.JSONDecodeError, RuntimeError) as exc:
            payload = disconnected_payload(str(exc))
            print(f"[madar-dashboard] SSH probe failed: {exc}")
        if payload.get("cluster", {}).get("connected"):
            _evaluate_notification_events(payload, gen=gen)
            with _CACHE_LOCK:
                same_gen = gen == _CACHE_GEN
                scope = history_db.scope_key()
            if same_gen:
                persisted = _sync_du_into_payload(payload)
                history_db.save_snapshot(scope, "metrics", persisted)
                history_db.record_cluster_sample(scope, persisted.get("cluster") or {})
                history_db.record_quota_samples(scope, persisted.get("storage") or {})
        with _CACHE_LOCK:
            _store_cache_locked(payload, du_state=du_state_before, gen=gen)
            _sync_cache_du_locked()
            return _CACHE["payload"] or payload
    finally:
        with _PROBE_COND:
            _PROBE_IN_FLIGHT = False
            _PROBE_COND.notify_all()


def trigger_background_refresh(force_du: bool = False, force_static: bool = False) -> None:
    with _PROBE_COND:
        if _PROBE_IN_FLIGHT:
            return
    threading.Thread(
        target=_run_probe_singleflight,
        kwargs={"force_du": force_du, "force_static": force_static},
        daemon=True,
    ).start()


def load_metrics_response(force: bool = False, accept_gzip: bool = False) -> tuple[dict, bytes, bool]:
    """Return ``(payload_dict, serialized_bytes, is_gzipped)`` using SWR & singleflight."""
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CACHE["payload"]
        if not force and cached is not None:
            connected = bool(cached.get("cluster", {}).get("connected"))
            ttl = _connected_cache_ttl() if connected else _CACHE_TTL_DISCONNECTED
            age = now - _CACHE["at"]
            if age < ttl:
                _sync_cache_du_locked()
                data = _CACHE["gzip_bytes"] if accept_gzip else _CACHE["json_bytes"]
                return _CACHE["payload"], data, accept_gzip
            if connected and age < _CACHE_STALE_TTL:
                _sync_cache_du_locked()
                if not _CACHE["swr_json"]:
                    swr_payload = {**_CACHE["payload"], "cluster": {**_CACHE["payload"]["cluster"], "refreshing": True}}
                    swr_json, swr_gzip = _encode_payload(swr_payload)
                    _CACHE["swr_json"] = swr_json
                    _CACHE["swr_gzip"] = swr_gzip
                trigger_background_refresh(force_du=False, force_static=False)
                data = _CACHE["swr_gzip"] if accept_gzip else _CACHE["swr_json"]
                return _CACHE["payload"], data, accept_gzip

    payload = _run_probe_singleflight(force_du=force, force_static=force)
    with _CACHE_LOCK:
        if _CACHE["payload"] is payload and _CACHE["json_bytes"]:
            data = _CACHE["gzip_bytes"] if accept_gzip else _CACHE["json_bytes"]
            return payload, data, accept_gzip
    raw, gz = _encode_payload(payload)
    return payload, (gz if accept_gzip else raw), accept_gzip


def load_job_history(days: int = 7, force: bool = False) -> dict:
    """Fetch and cache ``sacct`` history for the logged-in user over ``days`` days."""
    clamped_days = max(1, min(int(days), 30))
    now = time.monotonic()
    with _HISTORY_COND:
        cached = _HISTORY_CACHE.get(clamped_days)
        if not force and cached is not None and (now - cached["at"]) < _HISTORY_TTL:
            return cached["payload"]
        if clamped_days in _HISTORY_IN_FLIGHT:
            while clamped_days in _HISTORY_IN_FLIGHT:
                _HISTORY_COND.wait()
            cached = _HISTORY_CACHE.get(clamped_days)
            if cached is not None:
                return cached["payload"]
        _HISTORY_IN_FLIGHT.add(clamped_days)

    try:
        with _CACHE_LOCK:
            gen = _CACHE_GEN
            fallback_user = _INIT_FS_CACHE["user"] or clean_login_name(settings.CURRENT.ssh_user)
        started = time.monotonic()
        raw = run_remote(
            remote.build_sacct_history_command(clamped_days),
            timeout=max(settings.CURRENT.ssh_timeout, 25),
        )
        elapsed_ms = max(round((time.monotonic() - started) * 1000), 1)
        parsed = parse_sacct_history(raw, include_active=False)
        payload = {
            "ok": True,
            "days": clamped_days,
            "user": clean_login_name(parsed["user"]) or fallback_user,
            "probe_ms": elapsed_ms,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "summary": parsed["summary"],
            "jobs": parsed["jobs"],
        }
        with _CACHE_LOCK:
            same_gen = gen == _CACHE_GEN
        if same_gen:
            with _HISTORY_LOCK:
                _HISTORY_CACHE[clamped_days] = {"at": time.monotonic(), "payload": payload}
        return payload
    except subprocess.TimeoutExpired as exc:
        secs = f"{exc.timeout:g}s" if exc.timeout else "timeout"
        return {"ok": False, "days": clamped_days, "error": f"SSH history query timed out after {secs}"}
    except (OSError, RuntimeError, ValueError) as exc:
        return {"ok": False, "days": clamped_days, "error": str(exc)}
    finally:
        with _HISTORY_COND:
            _HISTORY_IN_FLIGHT.discard(clamped_days)
            _HISTORY_COND.notify_all()


def inspect_user_job(job_id: str, max_lines: int = 250, max_bytes: int = 65536) -> dict:
    """Fetch read-only ``scontrol``/``sacct`` details and ``stdout``/``stderr`` tail for one own job."""
    norm_id = (job_id or "").strip()
    if not is_valid_job_id(norm_id):
        return {"ok": False, "error_kind": "invalid", "error": "Invalid Slurm job ID"}
    clamped_lines = max(20, min(int(max_lines), 1000))
    clamped_bytes = max(4096, min(int(max_bytes), 262144))
    try:
        started = time.monotonic()
        raw = run_remote(
            remote.build_job_inspect_command(norm_id, max_bytes=clamped_bytes),
            timeout=max(settings.CURRENT.ssh_timeout, 20),
        )
        elapsed_ms = max(round((time.monotonic() - started) * 1000), 1)
        sections = remote.split_inspect_sections(raw)
        result = parse_job_inspect(sections, job_id=norm_id, max_lines=clamped_lines, max_bytes=clamped_bytes)
        result["probe_ms"] = elapsed_ms
        result["fetched_at"] = datetime.now(timezone.utc).isoformat()
        return result
    except subprocess.TimeoutExpired as exc:
        secs = f"{exc.timeout:g}s" if exc.timeout else "timeout"
        return {"ok": False, "error_kind": "timeout", "error": f"SSH inspect timed out after {secs}"}
    except (OSError, RuntimeError, ValueError) as exc:
        return {"ok": False, "error_kind": "ssh_error", "error": str(exc)}


def note_desktop_client_poll() -> None:
    """Record that the Tauri desktop background poller is alive and handling OS notifications."""
    global _LAST_DESKTOP_POLL_AT
    with _DESKTOP_POLL_LOCK:
        _LAST_DESKTOP_POLL_AT = time.monotonic()


def is_desktop_shell_active() -> bool:
    """Return True if the Tauri desktop shell polled within the last 6 minutes."""
    with _DESKTOP_POLL_LOCK:
        if _LAST_DESKTOP_POLL_AT <= 0.0:
            return False
        ttl = max((settings.CURRENT.refresh_ms / 1000.0) * 2.5, 120.0)
        return (time.monotonic() - _LAST_DESKTOP_POLL_AT) <= ttl


def latest_event_seq() -> int:
    with _EVENTS_LOCK:
        return _EVENT_SEQ


def get_events_since(since_seq: int = 0) -> dict:
    with _EVENTS_LOCK:
        seq = _EVENT_SEQ
        events = [ev for ev in _RECENT_EVENTS if ev["seq"] > since_seq]
    return {"ok": True, "latest_seq": seq, "events": events}


def get_insights(days: int = 30, tz_offset_min: int | None = None) -> dict:
    """Return local SQLite heatmap, quota growth forecasts, and SSH transport stats."""
    scope = history_db.scope_key()
    return {
        "ok": True,
        "db": history_db.db_status(scope),
        "transport": transport_stats(),
        "quota_trends": history_db.build_quota_trends(scope, days=14),
        "heatmap": history_db.build_heatmap(scope, days=days, tz_offset_min=tz_offset_min),
    }


def get_offline_snapshot() -> dict:
    """Return the latest saved ``metrics`` snapshot for the current SSH scope."""
    scope = history_db.scope_key()
    snap = history_db.load_snapshot(scope, "metrics")
    if not snap:
        return {"ok": True, "has_snapshot": False, "saved_at": None, "age_seconds": None, "payload": None}
    saved_ts = float(snap["saved_at"])
    age_s = max(round(time.time() - saved_ts, 1), 0.0)
    saved_iso = datetime.fromtimestamp(saved_ts, tz=timezone.utc).isoformat()
    return {
        "ok": True,
        "has_snapshot": True,
        "saved_at": saved_iso,
        "age_seconds": age_s,
        "payload": snap["payload"],
    }


def send_test_notification(lang: str = "zh") -> dict:
    is_en = (lang or "").lower().startswith("en")
    title = "Madar HPC Monitor · Test Alert" if is_en else "Madar HPC 监控 · 测试通知"
    body = (
        "System notifications are active for job transitions, idle GPU alerts and storage quotas."
        if is_en
        else "本机通知已就绪：任务上机/异常退出、空闲卡蹲卡与存储配额超限将自动提醒。"
    )
    sent_os = False
    if is_desktop_shell_active():
        sent_os = platforms.current().send_notification(title, body)
    return {"ok": True, "desktop_dispatched": sent_os, "title": title, "body": body}


def _append_event_locked(
    kind: str,
    level: str,
    title_zh: str,
    body_zh: str,
    title_en: str,
    body_en: str,
    job_id: str = "",
) -> dict:
    global _EVENT_SEQ
    _EVENT_SEQ += 1
    ev = {
        "seq": _EVENT_SEQ,
        "at": datetime.now(timezone.utc).isoformat(),
        "kind": kind,
        "level": level,
        "job_id": job_id,
        "title_zh": title_zh,
        "body_zh": body_zh,
        "title_en": title_en,
        "body_en": body_en,
    }
    _RECENT_EVENTS.append(ev)
    return ev


def _current_quota_breaches(storage: dict) -> list[tuple[str, str, str, str, str]]:
    """Return ``(key, title_zh, body_zh, title_en, body_en)`` for quotas >=90% or over soft limit."""
    breaches: list[tuple[str, str, str, str, str]] = []
    home_used = float(storage.get("home_used_gb") or 0.0)
    home_quota = float(storage.get("home_quota_gb") or 0.0)
    if home_quota > 0:
        pct = round(home_used / home_quota * 100.0, 1)
        if pct >= 90.0:
            breaches.append((
                "home",
                "⚠ 主目录配额告警 ($HOME)",
                f"已用 {home_used:.1f} / {home_quota:.0f} GB ({pct}%)，满额后将无法提交新的 Slurm 作业",
                "⚠ Home Quota Warning ($HOME)",
                f"Used {home_used:.1f} / {home_quota:.0f} GB ({pct}%). New Slurm jobs fail once full.",
            ))
    for proj in (storage.get("project") or {}).get("quotas") or []:
        p_name = proj.get("name") or ""
        p_used = float(proj.get("used_tb") or 0.0)
        p_quota = float(proj.get("quota_tb") or 0.0)
        p_soft = bool(proj.get("over_soft"))
        if p_name and p_quota > 0:
            pct = round(p_used / p_quota * 100.0, 1)
            if p_soft or pct >= 90.0:
                soft_zh = "（已超软配额）" if p_soft else ""
                soft_en = " (over soft limit)" if p_soft else ""
                breaches.append((
                    f"proj:{p_name}",
                    f"⚠ 项目存储配额告警 (/dpc/{p_name})",
                    f"/dpc/{p_name} 已用 {p_used:.2f} / {p_quota:.2f} TiB ({pct}%){soft_zh}",
                    f"⚠ Project Quota Warning (/dpc/{p_name})",
                    f"/dpc/{p_name} used {p_used:.2f} / {p_quota:.2f} TiB ({pct}%){soft_en}",
                ))
    return breaches


def _quota_usage_pct_map(storage: dict) -> dict[str, tuple[float, bool]]:
    out: dict[str, tuple[float, bool]] = {}
    home_quota = float(storage.get("home_quota_gb") or 0.0)
    if home_quota > 0:
        out["home"] = (float(storage.get("home_used_gb") or 0.0) / home_quota * 100.0, False)
    for proj in (storage.get("project") or {}).get("quotas") or []:
        p_name = proj.get("name") or ""
        p_quota = float(proj.get("quota_tb") or 0.0)
        if p_name and p_quota > 0:
            out[f"proj:{p_name}"] = (float(proj.get("used_tb") or 0.0) / p_quota * 100.0, bool(proj.get("over_soft")))
    return out


def _evaluate_notification_events(payload: dict, gen: int | None = None) -> list[dict]:
    """Compare ``payload`` against the previous snapshot and record user-facing transition events."""
    cluster = payload.get("cluster") or {}
    if not cluster.get("connected"):
        return []
    storage = payload.get("storage") or {}
    user = clean_login_name(storage.get("user") or "")
    if not user:
        return []

    current_my_jobs: dict[str, dict] = {}
    for job in payload.get("jobs") or []:
        if job.get("is_mine") or job.get("owner") == user:
            jid = str(job.get("id") or "").strip()
            if jid:
                current_my_jobs[jid] = {
                    "id": jid,
                    "name": job.get("name") or jid,
                    "status": job.get("status") or "",
                    "node": job.get("node") or "",
                    "gpus": to_int(str(job.get("gpus") or 0), 0),
                }

    usable_idle = max(to_int(str(cluster.get("gpu_idle") or 0), 0) - to_int(str(cluster.get("gpu_stranded") or 0), 0), 0)
    breaches = _current_quota_breaches(storage)
    usage_map = _quota_usage_pct_map(storage)

    with _EVENTS_LOCK:
        if not _WATCH_STATE["initialized"] or _WATCH_STATE["user"] != user:
            _WATCH_STATE.update({
                "initialized": True,
                "user": user,
                "my_jobs": current_my_jobs,
                "prev_usable_idle": usable_idle,
                "last_gpu_alert_at": 0.0,
                "alerted_quotas": {b[0] for b in breaches},
            })
            return []

        prev_my_jobs = dict(_WATCH_STATE["my_jobs"])
        prev_usable_idle = _WATCH_STATE["prev_usable_idle"]
        last_gpu_alert_at = float(_WATCH_STATE["last_gpu_alert_at"])
        alerted_quotas = set(_WATCH_STATE["alerted_quotas"])

    notify_jobs_on = bool(settings.CURRENT.notify_jobs)
    disappeared_ids = (
        [jid for jid in prev_my_jobs if jid not in current_my_jobs and is_valid_job_id(jid)]
        if notify_jobs_on
        else []
    )

    sacct_by_id: dict[str, dict] = {}
    if disappeared_ids:
        with _HISTORY_LOCK:
            _HISTORY_CACHE.clear()
        try:
            sacct_raw = run_remote(
                remote.build_sacct_jobs_command(disappeared_ids[:12]),
                timeout=min(max(settings.CURRENT.ssh_timeout, 10), 15),
            )
            sacct_parsed = parse_sacct_history(sacct_raw, include_active=False)
            sacct_by_id = {item["id"]: item for item in sacct_parsed["jobs"]}
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
            sacct_by_id = {}

    if gen is not None:
        with _CACHE_LOCK:
            if gen != _CACHE_GEN:
                return []

    emitted: list[dict] = []
    now = time.monotonic()
    with _EVENTS_LOCK:
        if _WATCH_STATE["user"] != user:
            return []

        if notify_jobs_on:
            for jid, cur in current_my_jobs.items():
                prev = prev_my_jobs.get(jid)
                if prev and prev["status"] != "RUNNING" and cur["status"] == "RUNNING":
                    node_zh = cur["node"] or "计算节点"
                    node_en = cur["node"] or "compute node"
                    emitted.append(_append_event_locked(
                        kind="job_started",
                        level="info",
                        title_zh=f"▶ 任务已上机运行 · #{jid}",
                        body_zh=f"{cur['name']} 已在 {node_zh} 启动 ({cur['gpus']} GPU)",
                        title_en=f"▶ Job Started · #{jid}",
                        body_en=f"{cur['name']} is now RUNNING on {node_en} ({cur['gpus']} GPU)",
                        job_id=jid,
                    ))

            for jid in disappeared_ids:
                prev = prev_my_jobs[jid]
                rec = sacct_by_id.get(jid)
                jname = (rec["name"] if rec else prev["name"]) or jid
                if rec and rec["diagnosis"] == "oom":
                    rss_note = (
                        f"峰值 {rec['max_rss_gb']:.1f}/{round(rec['node_alloc_mem_gb'])}G · "
                        if (rec["max_rss_gb"] is not None and rec["node_alloc_mem_gb"] > 0)
                        else ""
                    )
                    rss_en = (
                        f"peak {rec['max_rss_gb']:.1f}/{round(rec['node_alloc_mem_gb'])}G · "
                        if (rec["max_rss_gb"] is not None and rec["node_alloc_mem_gb"] > 0)
                        else ""
                    )
                    emitted.append(_append_event_locked(
                        kind="job_finished",
                        level="error",
                        title_zh=f"⚠ 任务内存溢出 (OOM) · #{jid}",
                        body_zh=f"{jname} 因超出内存上限终止（{rss_note}耗时 {rec['elapsed']}）",
                        title_en=f"⚠ Job OOM Killed · #{jid}",
                        body_en=f"{jname} exceeded memory limit ({rss_en}elapsed {rec['elapsed']})",
                        job_id=jid,
                    ))
                elif rec and rec["diagnosis"] == "timeout":
                    emitted.append(_append_event_locked(
                        kind="job_finished",
                        level="warn",
                        title_zh=f"⏱ 任务达到墙钟时限 · #{jid}",
                        body_zh=f"{jname} 运行 {rec['elapsed']} 触达 --time 时限退出",
                        title_en=f"⏱ Job Timed Out · #{jid}",
                        body_en=f"{jname} reached walltime limit after {rec['elapsed']}",
                        job_id=jid,
                    ))
                elif rec and rec["diagnosis"] in {"failed", "node_fail"}:
                    emitted.append(_append_event_locked(
                        kind="job_finished",
                        level="error",
                        title_zh=f"⚠ 任务异常退出 ({rec['state']}) · #{jid}",
                        body_zh=f"{jname} 退出码 {rec['exit_code']} · 运行 {rec['elapsed']}",
                        title_en=f"⚠ Job Failed ({rec['state']}) · #{jid}",
                        body_en=f"{jname} exited with {rec['exit_code']} after {rec['elapsed']}",
                        job_id=jid,
                    ))
                elif rec and rec["state"] == "CANCELLED":
                    emitted.append(_append_event_locked(
                        kind="job_finished",
                        level="info",
                        title_zh=f"任务已取消 · #{jid}",
                        body_zh=f"{jname} 已取消（运行 {rec['elapsed']}）",
                        title_en=f"Job Cancelled · #{jid}",
                        body_en=f"{jname} was cancelled (elapsed {rec['elapsed']})",
                        job_id=jid,
                    ))
                else:
                    el_zh = f"（耗时 {rec['elapsed']}）" if rec and rec.get("elapsed") else ""
                    el_en = f" (elapsed {rec['elapsed']})" if rec and rec.get("elapsed") else ""
                    emitted.append(_append_event_locked(
                        kind="job_finished",
                        level="ok",
                        title_zh=f"✓ 任务已完成 · #{jid}",
                        body_zh=f"{jname} 已运行结束{el_zh}",
                        title_en=f"✓ Job Completed · #{jid}",
                        body_en=f"{jname} finished{el_en}",
                        job_id=jid,
                    ))

        min_gpus = int(settings.CURRENT.notify_gpu_idle_min or 0)
        if (
            min_gpus > 0
            and prev_usable_idle is not None
            and prev_usable_idle < min_gpus
            and usable_idle >= min_gpus
            and (last_gpu_alert_at == 0.0 or (now - last_gpu_alert_at) >= _GPU_ALERT_COOLDOWN)
        ):
            free_nodes: list[str] = []
            for node in payload.get("nodes") or []:
                if node.get("mode") != "normal":
                    continue
                n_free = max(to_int(str(node.get("total") or 0)) - to_int(str(node.get("allocated") or 0)), 0)
                n_usable = max(n_free - to_int(str(node.get("stranded_gpus") or 0)), 0)
                if n_usable > 0:
                    free_nodes.append(f"{node['name']}×{n_usable}")
            nodes_note_zh = f"（节点：{', '.join(free_nodes[:4])}）" if free_nodes else ""
            nodes_note_en = f" (nodes: {', '.join(free_nodes[:4])})" if free_nodes else ""
            emitted.append(_append_event_locked(
                kind="gpu_available",
                level="ok",
                title_zh=f"⚡ 空闲 GPU 提醒：{usable_idle} 张可用",
                body_zh=f"集群已释放 {usable_idle} 张非搁浅可调度 GPU，达到提醒阈值 ≥{min_gpus} 张{nodes_note_zh}",
                title_en=f"⚡ Idle GPUs Ready: {usable_idle} Available",
                body_en=f"{usable_idle} non-stranded GPUs are now schedulable (threshold ≥{min_gpus}){nodes_note_en}",
            ))
            last_gpu_alert_at = now

        for key in list(alerted_quotas):
            pct, over_soft = usage_map.get(key, (0.0, False))
            if not over_soft and pct < 85.0:
                alerted_quotas.discard(key)

        if settings.CURRENT.notify_quota:
            for key, t_zh, b_zh, t_en, b_en in breaches:
                if key not in alerted_quotas:
                    alerted_quotas.add(key)
                    emitted.append(_append_event_locked(
                        kind="quota_alert",
                        level="warn",
                        title_zh=t_zh,
                        body_zh=b_zh,
                        title_en=t_en,
                        body_en=b_en,
                    ))

        _WATCH_STATE.update({
            "my_jobs": current_my_jobs,
            "prev_usable_idle": usable_idle,
            "last_gpu_alert_at": last_gpu_alert_at,
            "alerted_quotas": alerted_quotas,
        })
    return emitted
