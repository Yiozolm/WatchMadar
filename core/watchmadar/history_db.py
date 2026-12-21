"""Lightweight stdlib SQLite time-series store for WatchMadar.

Stores:
* latest offline ``metrics`` snapshot and persisted ``du`` scan caches,
* 5-minute bucketed cluster allocation samples for the 7x24h tidal heatmap,
* 30-minute bucketed ``$HOME`` / ``/dpc`` quota samples for growth & ETA forecasts.

Every record is isolated by connection ``scope`` (``host|user|port``) so
switching targets or running isolated tests never mixes accounts. Any SQLite
or filesystem failure degrades gracefully to in-memory operation.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import paths, settings

CLUSTER_BUCKET_SECONDS = 300       # 5 min
QUOTA_BUCKET_SECONDS = 1800        # 30 min
CLUSTER_RETENTION_DAYS = 90
QUOTA_RETENTION_DAYS = 180
PRUNE_INTERVAL_SECONDS = 3600.0
MIN_TREND_SPAN_SECONDS = 3600.0    # require >= 1 h before extrapolating daily rate
FLAT_GROWTH_EPS_GB_DAY = 0.01
MAX_SPARK_POINTS = 24
DEFAULT_HEATMAP_DAYS = 30

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshots (
    scope TEXT NOT NULL,
    kind TEXT NOT NULL,
    subkey TEXT NOT NULL DEFAULT '',
    saved_at REAL NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (scope, kind, subkey)
);
CREATE TABLE IF NOT EXISTS cluster_samples (
    scope TEXT NOT NULL,
    ts INTEGER NOT NULL,
    gpu_total INTEGER NOT NULL,
    gpu_online INTEGER NOT NULL,
    gpu_allocated INTEGER NOT NULL,
    gpu_idle INTEGER NOT NULL,
    gpu_stranded INTEGER NOT NULL,
    gpu_utilization INTEGER NOT NULL,
    active_jobs INTEGER NOT NULL,
    queued_jobs INTEGER NOT NULL,
    PRIMARY KEY (scope, ts)
);
CREATE TABLE IF NOT EXISTS quota_samples (
    scope TEXT NOT NULL,
    target_key TEXT NOT NULL,
    ts INTEGER NOT NULL,
    used_gb REAL NOT NULL,
    quota_gb REAL NOT NULL,
    soft_quota_gb REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (scope, target_key, ts)
);
CREATE INDEX IF NOT EXISTS idx_cluster_scope_ts ON cluster_samples (scope, ts);
CREATE INDEX IF NOT EXISTS idx_quota_scope_key_ts ON quota_samples (scope, target_key, ts);
"""

_DB_LOCK = threading.Lock()
_CONN: sqlite3.Connection | None = None
_CONN_PATH: Path | None = None
_DISABLED_PATH: Path | None = None
_LAST_PRUNE_AT: dict[str, float] = {}


def scope_key(host: str | None = None, user: str | None = None, port: str | None = None) -> str:
    """Return the account isolation key for the active or supplied SSH target."""
    h = settings.CURRENT.ssh_host if host is None else host
    u = settings.CURRENT.ssh_user if user is None else user
    p = settings.CURRENT.ssh_port if port is None else port
    return f"{h}|{u}|{p}"


def resolve_db_path() -> Path:
    explicit = os.environ.get("MADAR_DB_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    if os.environ.get("MADAR_SETTINGS_FILE", "").strip():
        return settings.settings_file().parent / "watchmadar.db"
    return paths.DATA_DIR / "watchmadar.db"


def _local_tz_offset_min() -> int:
    offset = datetime.now().astimezone().utcoffset()
    return int(round(offset.total_seconds() / 60.0)) if offset is not None else 0


def _ensure_conn_locked() -> tuple[sqlite3.Connection, Path] | tuple[None, None]:
    global _CONN, _CONN_PATH, _DISABLED_PATH
    target = resolve_db_path()
    if _CONN is not None and _CONN_PATH == target:
        return _CONN, target
    if _CONN is not None:
        try:
            _CONN.close()
        except sqlite3.Error:
            pass
        _CONN = None
        _CONN_PATH = None
    if _DISABLED_PATH == target:
        return None, None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(target), timeout=5.0, check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA_SQL)
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', '1')")
        conn.commit()
        _CONN = conn
        _CONN_PATH = target
        return conn, target
    except (OSError, sqlite3.Error) as exc:
        print(f"[madar-dashboard] sqlite history store disabled ({target}): {exc}")
        _DISABLED_PATH = target
        return None, None


def close() -> None:
    """Close the active SQLite connection (used on shutdown and in tests)."""
    global _CONN, _CONN_PATH, _DISABLED_PATH
    with _DB_LOCK:
        if _CONN is not None:
            try:
                _CONN.close()
            except sqlite3.Error:
                pass
        _CONN = None
        _CONN_PATH = None
        _DISABLED_PATH = None
        _LAST_PRUNE_AT.clear()


def _maybe_prune_locked(conn: sqlite3.Connection, scope: str, now_ts: float) -> None:
    last = _LAST_PRUNE_AT.get(scope, 0.0)
    if last > 0.0 and (now_ts - last) < PRUNE_INTERVAL_SECONDS:
        return
    cluster_cutoff = int(now_ts - CLUSTER_RETENTION_DAYS * 86400)
    quota_cutoff = int(now_ts - QUOTA_RETENTION_DAYS * 86400)
    conn.execute("DELETE FROM cluster_samples WHERE scope = ? AND ts < ?", (scope, cluster_cutoff))
    conn.execute("DELETE FROM quota_samples WHERE scope = ? AND ts < ?", (scope, quota_cutoff))
    _LAST_PRUNE_AT[scope] = now_ts


def save_snapshot(scope: str, kind: str, payload: dict, subkey: str = "", saved_at: float | None = None) -> bool:
    """Persist a JSON snapshot (``metrics``, ``home_du``, or ``project_du``)."""
    ts = float(time.time() if saved_at is None else saved_at)
    try:
        encoded = json.dumps(payload, ensure_ascii=False)
    except (TypeError, ValueError):
        return False
    with _DB_LOCK:
        conn, _ = _ensure_conn_locked()
        if conn is None:
            return False
        try:
            conn.execute(
                "INSERT OR REPLACE INTO snapshots (scope, kind, subkey, saved_at, payload_json) VALUES (?, ?, ?, ?, ?)",
                (scope, kind, subkey, ts, encoded),
            )
            conn.commit()
            return True
        except sqlite3.Error as exc:
            print(f"[madar-dashboard] snapshot write failed ({kind}): {exc}")
            return False


def load_snapshot(scope: str, kind: str, subkey: str = "") -> dict | None:
    """Load one persisted snapshot as ``{'saved_at': float, 'payload': dict}``."""
    with _DB_LOCK:
        conn, _ = _ensure_conn_locked()
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT saved_at, payload_json FROM snapshots WHERE scope = ? AND kind = ? AND subkey = ?",
                (scope, kind, subkey),
            ).fetchone()
        except sqlite3.Error:
            return None
    if row is None:
        return None
    try:
        payload = json.loads(row[1])
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return {"saved_at": float(row[0]), "payload": payload}


def load_snapshots_by_kind(scope: str, kind: str) -> list[dict]:
    """Load all persisted snapshots for ``(scope, kind)``."""
    with _DB_LOCK:
        conn, _ = _ensure_conn_locked()
        if conn is None:
            return []
        try:
            rows = conn.execute(
                "SELECT subkey, saved_at, payload_json FROM snapshots WHERE scope = ? AND kind = ?",
                (scope, kind),
            ).fetchall()
        except sqlite3.Error:
            return []
    out: list[dict] = []
    for subkey, saved_at, raw_json in rows:
        try:
            payload = json.loads(raw_json)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            out.append({"subkey": str(subkey), "saved_at": float(saved_at), "payload": payload})
    return out


def delete_snapshot(scope: str, kind: str, subkey: str = "") -> None:
    with _DB_LOCK:
        conn, _ = _ensure_conn_locked()
        if conn is None:
            return
        try:
            conn.execute(
                "DELETE FROM snapshots WHERE scope = ? AND kind = ? AND subkey = ?",
                (scope, kind, subkey),
            )
            conn.commit()
        except sqlite3.Error:
            pass


def record_cluster_sample(scope: str, cluster: dict, ts: float | None = None) -> bool:
    """Write a 5-minute bucketed cluster allocation sample."""
    if not cluster or not cluster.get("connected"):
        return False
    now_ts = float(time.time() if ts is None else ts)
    bucket = int(now_ts // CLUSTER_BUCKET_SECONDS) * CLUSTER_BUCKET_SECONDS
    with _DB_LOCK:
        conn, _ = _ensure_conn_locked()
        if conn is None:
            return False
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO cluster_samples (
                    scope, ts, gpu_total, gpu_online, gpu_allocated,
                    gpu_idle, gpu_stranded, gpu_utilization, active_jobs, queued_jobs
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scope,
                    bucket,
                    int(cluster.get("gpu_total") or 0),
                    int(cluster.get("gpu_online") or 0),
                    int(cluster.get("gpu_allocated") or 0),
                    int(cluster.get("gpu_idle") or 0),
                    int(cluster.get("gpu_stranded") or 0),
                    int(cluster.get("gpu_utilization") or 0),
                    int(cluster.get("active_jobs") or 0),
                    int(cluster.get("queued_jobs") or 0),
                ),
            )
            _maybe_prune_locked(conn, scope, now_ts)
            conn.commit()
            return True
        except sqlite3.Error as exc:
            print(f"[madar-dashboard] cluster sample write failed: {exc}")
            return False


def record_quota_samples(scope: str, storage: dict, ts: float | None = None) -> int:
    """Write 30-minute bucketed quota samples for ``$HOME`` and quoted ``/dpc`` projects."""
    if not isinstance(storage, dict):
        return 0
    now_ts = float(time.time() if ts is None else ts)
    bucket = int(now_ts // QUOTA_BUCKET_SECONDS) * QUOTA_BUCKET_SECONDS
    rows: list[tuple[str, str, int, float, float, float]] = []

    home_quota_gb = float(storage.get("home_quota_gb") or 0.0)
    home_used_gb = float(storage.get("home_used_gb") or 0.0)
    has_home_value = storage.get("quota_source") == "cluster_quota" or home_used_gb > 0.0
    if home_quota_gb > 0.0 and has_home_value:
        rows.append((scope, "home", bucket, round(home_used_gb, 4), round(home_quota_gb, 4), 0.0))

    for proj in (storage.get("project") or {}).get("quotas") or []:
        name = str(proj.get("name") or "").strip()
        quota_gb = float(proj.get("quota_gb") or 0.0)
        if not quota_gb and float(proj.get("quota_tb") or 0.0) > 0.0:
            quota_gb = float(proj.get("quota_tb") or 0.0) * 1024.0
        used_gb = float(proj.get("used_gb") or 0.0)
        if not used_gb and float(proj.get("used_tb") or 0.0) > 0.0:
            used_gb = float(proj.get("used_tb") or 0.0) * 1024.0
        soft_gb = float(proj.get("soft_quota_gb") or 0.0)
        if not soft_gb and float(proj.get("soft_quota_tb") or 0.0) > 0.0:
            soft_gb = float(proj.get("soft_quota_tb") or 0.0) * 1024.0
        if name and quota_gb > 0.0:
            rows.append((scope, f"proj:{name}", bucket, round(used_gb, 4), round(quota_gb, 4), round(soft_gb, 4)))

    if not rows:
        return 0
    with _DB_LOCK:
        conn, _ = _ensure_conn_locked()
        if conn is None:
            return 0
        try:
            conn.executemany(
                """
                INSERT OR REPLACE INTO quota_samples (
                    scope, target_key, ts, used_gb, quota_gb, soft_quota_gb
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            _maybe_prune_locked(conn, scope, now_ts)
            conn.commit()
            return len(rows)
        except sqlite3.Error as exc:
            print(f"[madar-dashboard] quota sample write failed: {exc}")
            return 0


def record_project_dir_sample(scope: str, path: str, used_gb: float, ts: float | None = None) -> bool:
    """Write a sample for an on-demand ``/dpc/<project>/<subdir>`` scan."""
    if not path:
        return False
    now_ts = int(time.time() if ts is None else ts)
    with _DB_LOCK:
        conn, _ = _ensure_conn_locked()
        if conn is None:
            return False
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO quota_samples (
                    scope, target_key, ts, used_gb, quota_gb, soft_quota_gb
                ) VALUES (?, ?, ?, ?, 0.0, 0.0)
                """,
                (scope, f"pdir:{path}", now_ts, round(max(float(used_gb), 0.0), 4)),
            )
            conn.commit()
            return True
        except sqlite3.Error:
            return False


def _downsample_points(rows: list[tuple[int, float, float, float]]) -> list[dict]:
    if len(rows) <= MAX_SPARK_POINTS:
        picked = rows
    else:
        step = (len(rows) - 1) / float(MAX_SPARK_POINTS - 1)
        picked = [rows[round(i * step)] for i in range(MAX_SPARK_POINTS)]
    return [{"ts": int(r[0]), "used_gb": round(float(r[1]), 3)} for r in picked]


def _linear_slope_gb_per_day(points: list[tuple[int, float]]) -> float:
    n = len(points)
    if n < 2:
        return 0.0
    t0 = float(points[0][0])
    xs = [(float(ts) - t0) / 86400.0 for ts, _ in points]
    ys = [float(val) for _, val in points]
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom <= 1e-12:
        return 0.0
    numer = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    return numer / denom


def _compute_target_trend(target_key: str, label: str, rows: list[tuple[int, float, float, float]]) -> dict:
    samples = len(rows)
    latest_ts, latest_used, latest_quota, latest_soft = rows[-1]
    span_seconds = max(float(latest_ts - rows[0][0]), 0.0)
    span_hours = round(span_seconds / 3600.0, 1)
    points = _downsample_points(rows)
    base = {
        "target_key": target_key,
        "label": label,
        "latest_gb": round(float(latest_used), 3),
        "quota_gb": round(float(latest_quota), 3),
        "soft_quota_gb": round(float(latest_soft), 3),
        "samples": samples,
        "span_hours": span_hours,
        "points": points,
    }
    if samples < 2 or span_seconds < MIN_TREND_SPAN_SECONDS:
        return {
            **base,
            "status": "collecting",
            "confidence": "none",
            "trend": "unknown",
            "daily_gb": None,
            "eta_days": None,
            "soft_eta_days": None,
        }

    slope = _linear_slope_gb_per_day([(r[0], r[1]) for r in rows])
    daily_gb = round(slope, 3)
    confidence = "high" if span_seconds >= 72 * 3600 else ("medium" if span_seconds >= 24 * 3600 else "low")
    if abs(daily_gb) < FLAT_GROWTH_EPS_GB_DAY:
        trend = "flat"
        eta_days = None
        soft_eta_days = None
    elif daily_gb < 0:
        trend = "shrinking"
        eta_days = None
        soft_eta_days = None
    else:
        trend = "growing"
        if latest_quota > 0:
            rem = max(latest_quota - latest_used, 0.0)
            eta_days = 0.0 if rem <= 0.0 else round(rem / daily_gb, 1)
        else:
            eta_days = None
        if latest_soft > 0:
            soft_rem = max(latest_soft - latest_used, 0.0)
            soft_eta_days = 0.0 if soft_rem <= 0.0 else round(soft_rem / daily_gb, 1)
        else:
            soft_eta_days = None

    return {
        **base,
        "status": "ready",
        "confidence": confidence,
        "trend": trend,
        "daily_gb": daily_gb,
        "eta_days": eta_days,
        "soft_eta_days": soft_eta_days,
    }


def build_quota_trends(scope: str, days: int = 14, now_ts: float | None = None) -> dict:
    """Compute growth rates and ETA-to-full forecasts for ``$HOME`` and ``/dpc`` targets."""
    clamped_days = max(1, min(int(days), 90))
    now = float(time.time() if now_ts is None else now_ts)
    cutoff = int(now - clamped_days * 86400)
    fallback_cutoff = int(now - 30 * 86400)
    with _DB_LOCK:
        conn, _ = _ensure_conn_locked()
        if conn is None:
            return {"days": clamped_days, "home": None, "projects": [], "project_dirs": []}
        try:
            rows = conn.execute(
                """
                SELECT target_key, ts, used_gb, quota_gb, soft_quota_gb
                FROM quota_samples
                WHERE scope = ? AND ts >= ?
                ORDER BY target_key, ts ASC
                """,
                (scope, cutoff),
            ).fetchall()
            if not rows and clamped_days < 30:
                rows = conn.execute(
                    """
                    SELECT target_key, ts, used_gb, quota_gb, soft_quota_gb
                    FROM quota_samples
                    WHERE scope = ? AND ts >= ?
                    ORDER BY target_key, ts ASC
                    """,
                    (scope, fallback_cutoff),
                ).fetchall()
        except sqlite3.Error:
            return {"days": clamped_days, "home": None, "projects": [], "project_dirs": []}

    grouped: dict[str, list[tuple[int, float, float, float]]] = {}
    for target_key, ts, used_gb, quota_gb, soft_quota_gb in rows:
        grouped.setdefault(str(target_key), []).append((int(ts), float(used_gb), float(quota_gb), float(soft_quota_gb)))

    home_trend = _compute_target_trend("home", "$HOME", grouped["home"]) if "home" in grouped else None
    projects = []
    project_dirs = []
    for key in sorted(grouped):
        if key.startswith("proj:"):
            name = key[5:]
            projects.append(_compute_target_trend(key, f"/dpc/{name}", grouped[key]))
        elif key.startswith("pdir:"):
            path = key[5:]
            project_dirs.append(_compute_target_trend(key, path, grouped[key]))

    return {
        "days": clamped_days,
        "home": home_trend,
        "projects": projects,
        "project_dirs": project_dirs,
    }


def build_heatmap(
    scope: str,
    days: int = DEFAULT_HEATMAP_DAYS,
    tz_offset_min: int | None = None,
    now_ts: float | None = None,
) -> dict:
    """Aggregate cluster samples into a 7x24 local-time busy/idle tidal matrix."""
    clamped_days = max(1, min(int(days), 90))
    offset_min = _local_tz_offset_min() if tz_offset_min is None else max(-720, min(840, int(tz_offset_min)))
    offset_sec = offset_min * 60
    now = float(time.time() if now_ts is None else now_ts)
    cutoff = int(now - clamped_days * 86400)

    with _DB_LOCK:
        conn, _ = _ensure_conn_locked()
        if conn is None:
            rows = []
        else:
            try:
                rows = conn.execute(
                    """
                    SELECT ts, gpu_idle, gpu_stranded, gpu_utilization, queued_jobs
                    FROM cluster_samples
                    WHERE scope = ? AND ts >= ?
                    ORDER BY ts ASC
                    """,
                    (scope, cutoff),
                ).fetchall()
            except sqlite3.Error:
                rows = []

    sums = [[[0.0, 0.0, 0.0, 0] for _ in range(24)] for _ in range(7)]
    covered_dates: set[tuple[int, int, int]] = set()
    for ts, gpu_idle, gpu_stranded, gpu_util, queued_jobs in rows:
        local_dt = datetime.fromtimestamp(float(ts) + offset_sec, tz=timezone.utc)
        day = local_dt.weekday()  # Mon=0 .. Sun=6
        hour = local_dt.hour
        usable_idle = max(int(gpu_idle) - int(gpu_stranded), 0)
        cell = sums[day][hour]
        cell[0] += float(gpu_util)
        cell[1] += float(usable_idle)
        cell[2] += float(queued_jobs)
        cell[3] += 1
        covered_dates.add((local_dt.year, local_dt.month, local_dt.day))

    cells: list[dict] = []
    populated: list[dict] = []
    for day in range(7):
        for hour in range(24):
            u_sum, i_sum, q_sum, count = sums[day][hour]
            if count > 0:
                entry = {
                    "day": day,
                    "hour": hour,
                    "avg_util": round(u_sum / count, 1),
                    "avg_usable_idle": round(i_sum / count, 1),
                    "avg_queued": round(q_sum / count, 1),
                    "samples": count,
                }
                populated.append(entry)
            else:
                entry = {
                    "day": day,
                    "hour": hour,
                    "avg_util": None,
                    "avg_usable_idle": None,
                    "avg_queued": None,
                    "samples": 0,
                }
            cells.append(entry)

    span_hours = round((rows[-1][0] - rows[0][0]) / 3600.0, 1) if len(rows) >= 2 else 0.0
    best_window = max(populated, key=lambda c: (c["avg_usable_idle"], -c["avg_util"], c["samples"])) if populated else None
    peak_window = max(populated, key=lambda c: (c["avg_util"], c["avg_queued"], c["samples"])) if populated else None

    return {
        "days": clamped_days,
        "tz_offset_min": offset_min,
        "total_samples": len(rows),
        "days_covered": len(covered_dates),
        "span_hours": span_hours,
        "cells": cells,
        "best_window": best_window,
        "peak_window": peak_window,
    }


def db_status(scope: str) -> dict:
    """Return lightweight metadata about the local SQLite database."""
    with _DB_LOCK:
        conn, db_path = _ensure_conn_locked()
        if conn is None or db_path is None:
            return {
                "enabled": False,
                "path_name": "watchmadar.db",
                "size_kb": 0,
                "cluster_samples": 0,
                "quota_samples": 0,
                "retention_days": CLUSTER_RETENTION_DAYS,
            }
        try:
            c_count = int(conn.execute("SELECT COUNT(*) FROM cluster_samples WHERE scope = ?", (scope,)).fetchone()[0])
            q_count = int(conn.execute("SELECT COUNT(*) FROM quota_samples WHERE scope = ?", (scope,)).fetchone()[0])
            size_bytes = db_path.stat().st_size if db_path.exists() else 0
            wal_path = db_path.with_name(db_path.name + "-wal")
            if wal_path.exists():
                size_bytes += wal_path.stat().st_size
            return {
                "enabled": True,
                "path_name": db_path.name,
                "size_kb": round(size_bytes / 1024.0, 1),
                "cluster_samples": c_count,
                "quota_samples": q_count,
                "retention_days": CLUSTER_RETENTION_DAYS,
            }
        except (OSError, sqlite3.Error):
            return {
                "enabled": False,
                "path_name": db_path.name,
                "size_kb": 0,
                "cluster_samples": 0,
                "quota_samples": 0,
                "retention_days": CLUSTER_RETENTION_DAYS,
            }
