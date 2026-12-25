"""Run a dashboard server against the fake cluster and record what its API returns.

Used by tests/test_api_regression.py; also a command for refreshing the
golden files after an intended change of the API output:

    python3 tests/support/api_capture.py tests/golden -- python3 server.py --port {port} --no-browser

``{port}`` in the command is replaced with a free port. Everything that depends
on time (timestamps, elapsed milliseconds) is normalized, so two runs of the
same code produce identical files. The golden files were first recorded from
the original single-file server.py (v1.0.0), and the restructured package
reproduced them byte for byte. Since then they were refreshed only for intended
changes, such as new web files or the separate ``cpu`` part of /api/metrics.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

FAKE_SSH = Path(__file__).resolve().parents[1] / "fake_cluster" / "ssh"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(base: str, path: str, method: str = "GET", body: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(base + path, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def get_json(base: str, path: str):
    status, headers, data = request(base, path)
    assert status == 200, (path, status, data[:200])
    return json.loads(data)


def post_json(base: str, path: str, payload: dict):
    status, headers, data = request(
        base, path, "POST", json.dumps(payload).encode(), {"Content-Type": "application/json"}
    )
    return status, json.loads(data) if status == 200 else data.decode("utf-8", "replace")


def normalize_metrics(payload: dict) -> dict:
    payload = json.loads(json.dumps(payload))
    cluster = payload.get("cluster", {})
    cluster.pop("last_updated", None)
    cluster.pop("probe_ms", None)
    return payload


def wait_for_full_metrics(base: str, deadline_s: float = 60) -> dict:
    deadline = time.monotonic() + deadline_s
    last = None
    while time.monotonic() < deadline:
        last = get_json(base, "/api/metrics")
        storage = last.get("storage") or {}
        if last["cluster"].get("connected") and not storage.get("scanning") and storage.get("subdirs"):
            if not last["cluster"].get("refreshing"):
                return last
        time.sleep(0.4)
    raise RuntimeError(f"metrics never settled: {json.dumps(last)[:400]}")


def capture(out: Path, cmd_template: list[str], cwd: str | None = None) -> Path:
    """Start ``cmd_template`` against the fake cluster, write the API results to ``out``."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    port = free_port()
    cmd = [part.replace("{port}", str(port)) for part in cmd_template]

    work = Path(tempfile.mkdtemp(prefix="madar-capture-"))
    settings_file = work / "settings.local.json"
    ssh_log = work / "ssh.log"
    env = dict(os.environ)
    env.update({
        "MADAR_SSH_BIN": str(FAKE_SSH),
        "MADAR_SETTINGS_FILE": str(settings_file),
        "MADAR_SSH_CONFIG": "",
        "MADAR_SSH_HOST": "madar",
        "MADAR_DASHBOARD_QUIET": "1",
        "MADAR_FAKE_SSH_LOG": str(ssh_log),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    for key in ("MADAR_SSH_USER", "MADAR_SSH_PORT", "MADAR_SSH_TIMEOUT", "MADAR_DASHBOARD_PORT"):
        env.pop(key, None)
    log = open(work / "server.log", "w")
    proc = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT, cwd=cwd)
    base = f"http://127.0.0.1:{port}"
    results: dict = {}
    try:
        started = time.monotonic()
        while True:
            try:
                if request(base, "/health")[0] == 200:
                    break
            except OSError:
                pass
            if time.monotonic() - started > 60 or proc.poll() is not None:
                raise RuntimeError("server did not start: " + (work / "server.log").read_text())
            time.sleep(0.1)
        startup_s = time.monotonic() - started
        if startup_s > 5:
            print(f"warning: the server took {startup_s:.1f}s to start")

        status, headers, body = request(base, "/health")
        results["health"] = {"status": status, "body": body.decode(), "content_type": headers.get("Content-Type")}

        metrics = wait_for_full_metrics(base)
        (out / "metrics_connected.json").write_text(json.dumps(normalize_metrics(metrics), ensure_ascii=False, indent=1, sort_keys=True))

        # gzip variant of the same payload
        status, headers, body = request(base, "/api/metrics", headers={"Accept-Encoding": "gzip"})
        results["metrics_gzip"] = {
            "status": status,
            "content_encoding": headers.get("Content-Encoding"),
            "vary": headers.get("Vary"),
            "cache_control": headers.get("Cache-Control"),
            "same_payload": normalize_metrics(json.loads(gzip.decompress(body))) == normalize_metrics(metrics),
        }

        results["settings_initial"] = get_json(base, "/api/settings")

        tests = {}
        for host in ("madar", "fail-auth", "fail-dns", "fail-refused", "fail-timeout", "fail-hostkey", "fail-unreachable"):
            status, res = post_json(base, "/api/test-connection", {"ssh_host": host, "ssh_user": "", "ssh_port": "", "ssh_timeout": 10})
            if isinstance(res, dict):
                res.pop("elapsed_ms", None)
            tests[host] = {"status": status, "result": res}
        status, res = post_json(base, "/api/test-connection", {"ssh_host": "-oProxyCommand=x"})
        tests["invalid_host"] = {"status": status, "result": res}
        status, res = post_json(base, "/api/test-connection", {"ssh_host": "madar", "ssh_port": "99999"})
        tests["invalid_port"] = {"status": status, "result": res}
        status, res = post_json(base, "/api/test-connection", {"ssh_host": "fail-hang", "ssh_timeout": 2})
        if isinstance(res, dict):
            res.pop("elapsed_ms", None)
        tests["hang_timeout"] = {"status": status, "result": res}
        results["test_connection"] = tests

        # Content-Type and body validation on the POST endpoints
        status, _, body = request(base, "/api/settings", "POST", b"{}", {"Content-Type": "text/plain"})
        results["post_wrong_type"] = status
        status, _, body = request(base, "/api/settings", "POST", b"[1,2]", {"Content-Type": "application/json"})
        results["post_not_object"] = status
        status, _, body = request(base, "/api/nope", "POST", b"{}", {"Content-Type": "application/json"})
        results["post_unknown"] = status

        # Save settings that do not change the connection, then ones that do.
        status, res = post_json(base, "/api/settings", {"refresh_ms": 30000, "ssh_timeout": 15})
        res.pop("save_error", None)
        results["settings_save_refresh"] = {"status": status, "result": res}
        results["settings_file_after_refresh"] = json.loads(settings_file.read_text())
        status, res = post_json(base, "/api/settings", {"refresh_ms": 12345, "ssh_timeout": 500, "ssh_port": "abc", "ssh_user": "-evil"})
        results["settings_save_invalid"] = {"status": status, "result": res}

        status, res = post_json(base, "/api/settings", {"ssh_host": "fail-auth"})
        results["settings_save_failhost"] = {"status": status, "result": res}
        disconnected = get_json(base, "/api/metrics")
        (out / "metrics_disconnected.json").write_text(json.dumps(normalize_metrics(disconnected), ensure_ascii=False, indent=1, sort_keys=True))

        status, res = post_json(base, "/api/settings", {"ssh_host": "madar"})
        reconnected = wait_for_full_metrics(base)
        results["reconnected_equals_first"] = normalize_metrics(reconnected) == normalize_metrics(metrics)
        forced = get_json(base, "/api/metrics?force=1")
        results["forced_connected"] = forced["cluster"]["connected"]

        static = {}
        for path in ("/", "/index.html", "/app.js", "/styles.css", "/logo.png", "/favicon.ico", "/missing.txt"):
            status, headers, body = request(base, path)
            entry = {
                "status": status,
                "content_type": headers.get("Content-Type"),
                "etag": headers.get("ETag"),
                "cache_control": headers.get("Cache-Control"),
                "sha256": hashlib.sha256(body).hexdigest() if status == 200 else None,
            }
            if status == 200 and headers.get("ETag"):
                s304, h304, _ = request(base, path, headers={"If-None-Match": headers["ETag"]})
                entry["revalidate_status"] = s304
                sgz, hgz, bgz = request(base, path, headers={"Accept-Encoding": "gzip"})
                entry["gzip_encoding"] = hgz.get("Content-Encoding")
                if hgz.get("Content-Encoding") == "gzip":
                    entry["gzip_roundtrip"] = gzip.decompress(bgz) == body
            static[path] = entry
        results["static"] = static
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()

    (out / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1, sort_keys=True))
    calls = [json.loads(line) for line in ssh_log.read_text().splitlines()] if ssh_log.exists() else []
    commands = sorted({c["command"] for c in calls})
    (out / "ssh_commands.json").write_text(json.dumps(commands, ensure_ascii=False, indent=1))
    (out / "ssh_options.json").write_text(json.dumps(sorted({json.dumps(c["options"], sort_keys=True) for c in calls}), indent=1))
    print(f"captured into {out} ({len(calls)} ssh calls); server log: {work / 'server.log'}")
    return out


def main() -> None:
    if "--" not in sys.argv or len(sys.argv) < 4:
        raise SystemExit(__doc__)
    capture(Path(sys.argv[1]), sys.argv[sys.argv.index("--") + 1 :])


if __name__ == "__main__":
    main()
