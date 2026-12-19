//! Menu-bar title and tooltip: idle GPUs and the user's own jobs.
//!
//! A background thread reads the core's `/api/metrics` at the refresh
//! interval chosen in the dashboard's settings (paused when that is "off"),
//! so the numbers stay current while the window is closed. Plain HTTP to
//! 127.0.0.1 with the standard library; no extra dependencies.

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::sync::{mpsc, Mutex, OnceLock};
use std::time::Duration;

use serde_json::Value;
use tauri::{AppHandle, Runtime};

use crate::{sidecar, TRAY_ID};

const DEFAULT_INTERVAL_MS: u64 = 60_000;
const WAITING_FOR_CORE_MS: u64 = 2_000;

/// Wakes the status thread early; `true` asks the core for a fresh probe.
static WAKE: OnceLock<Mutex<mpsc::Sender<bool>>> = OnceLock::new();

pub fn poke(force: bool) {
    if let Some(sender) = WAKE.get() {
        if let Ok(sender) = sender.lock() {
            let _ = sender.send(force);
        }
    }
}

pub fn start(app: AppHandle) {
    let (sender, wake) = mpsc::channel::<bool>();
    let _ = WAKE.set(Mutex::new(sender));
    let spawned = std::thread::Builder::new().name("madar-status".into()).spawn(move || {
        let mut force = false;
        let mut last_interval: Option<u64> = None;
        loop {
            let wait_ms = match sidecar::ready(&app) {
                Some(ready) => {
                    // When auto-refresh is paused (0 ms), check /api/settings rather than
                    // /api/metrics so we never trigger an SSH probe while paused.
                    let interval = if last_interval == Some(0) && !force {
                        let current = refresh_interval_ms(ready.port).unwrap_or(0);
                        if current > 0 {
                            update(&app, ready.port, false).unwrap_or(current)
                        } else {
                            0
                        }
                    } else {
                        update(&app, ready.port, force)
                            .or_else(|| refresh_interval_ms(ready.port))
                            .unwrap_or(DEFAULT_INTERVAL_MS)
                    };
                    last_interval = Some(interval);
                    if interval > 0 { interval } else { DEFAULT_INTERVAL_MS }
                }
                None => WAITING_FOR_CORE_MS,
            };
            force = match wake.recv_timeout(Duration::from_millis(wait_ms)) {
                Ok(forced) => forced,
                Err(mpsc::RecvTimeoutError::Timeout) => false,
                Err(mpsc::RecvTimeoutError::Disconnected) => break,
            };
        }
    });
    if let Err(err) = spawned {
        eprintln!("[madar-desktop] status thread not started: {err}");
    }
}

pub fn show_error<R: Runtime>(app: &AppHandle<R>, message: &str) {
    let first_line = message.lines().next().unwrap_or(message);
    set_tray(app, "!", &format!("Madar HPC Monitor\n{}", shorten(first_line, 120)));
}

fn update<R: Runtime>(app: &AppHandle<R>, port: u16, force: bool) -> Option<u64> {
    let path = if force { "/api/metrics?force=1" } else { "/api/metrics" };
    let (payload, refresh_ms) = match get_json_with_refresh(port, path) {
        Some((payload, header_ms)) => (Some(payload), header_ms),
        None => (None, None),
    };
    let (title, tooltip) = match payload.as_ref() {
        Some(data) => describe(data),
        None => ("—".to_string(), "Madar HPC Monitor\n后台服务无响应 / collector not responding".to_string()),
    };
    set_tray(app, &title, &tooltip);
    refresh_ms
}

/// Menu-bar title and tooltip for a `/api/metrics` payload.
pub(crate) fn describe(payload: &Value) -> (String, String) {
    let cluster = &payload["cluster"];
    if !cluster["connected"].as_bool().unwrap_or(false) {
        let reason = cluster["data_error"].as_str().unwrap_or("");
        return (
            "—".to_string(),
            format!("Madar HPC · 未连接 / disconnected\n{}", shorten(reason, 120)),
        );
    }
    let idle = cluster["gpu_idle"].as_i64().unwrap_or(0);
    let online = cluster["gpu_online"].as_i64().unwrap_or(0);
    let stranded = cluster["gpu_stranded"].as_i64().unwrap_or(0);
    let (mut running, mut pending) = (0, 0);
    if let Some(jobs) = payload["jobs"].as_array() {
        for job in jobs.iter().filter(|job| job["is_mine"].as_bool().unwrap_or(false)) {
            if job["status"].as_str() == Some("RUNNING") {
                running += 1;
            } else {
                pending += 1;
            }
        }
    }
    let short_of_cpu = if stranded > 0 { format!("（{stranded} 张缺 CPU）") } else { String::new() };
    (
        idle.to_string(),
        format!(
            "Madar HPC · 空闲 GPU {idle}/{online}{short_of_cpu}\n我的任务：运行 {running} · 排队 {pending}\nIdle GPUs {idle}/{online} · my jobs {running} running, {pending} pending"
        ),
    )
}

fn set_tray<R: Runtime>(app: &AppHandle<R>, title: &str, tooltip: &str) {
    if let Some(tray) = app.tray_by_id(TRAY_ID) {
        let _ = tray.set_tooltip(Some(tooltip));
        // Text next to the icon is a macOS feature; elsewhere the tooltip carries it.
        #[cfg(target_os = "macos")]
        let _ = tray.set_title(Some(title));
        #[cfg(not(target_os = "macos"))]
        let _ = title;
    }
}

fn refresh_interval_ms(port: u16) -> Option<u64> {
    get_json(port, "/api/settings")?["refresh_ms"].as_u64()
}

fn get_json(port: u16, path: &str) -> Option<Value> {
    get_json_with_refresh(port, path).map(|(value, _)| value)
}

fn get_json_with_refresh(port: u16, path: &str) -> Option<(Value, Option<u64>)> {
    let address = SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = TcpStream::connect_timeout(&address, Duration::from_secs(2)).ok()?;
    // A probe can take a while: the SSH timeout is up to 60 s, plus the queries.
    stream.set_read_timeout(Some(Duration::from_secs(120))).ok()?;
    let request = format!(
        "GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAccept: application/json\r\nConnection: close\r\n\r\n"
    );
    stream.write_all(request.as_bytes()).ok()?;
    let mut response = Vec::new();
    stream.read_to_end(&mut response).ok()?;
    parse_response_with_refresh(&response)
}

fn parse_response(response: &[u8]) -> Option<Value> {
    parse_response_with_refresh(response).map(|(value, _)| value)
}

fn parse_response_with_refresh(response: &[u8]) -> Option<(Value, Option<u64>)> {
    let split = response.windows(4).position(|window| window == b"\r\n\r\n")?;
    let head = std::str::from_utf8(&response[..split]).ok()?;
    let mut lines = head.lines();
    let status_ok = lines.next()?.split_whitespace().nth(1) == Some("200");
    if !status_ok {
        return None;
    }
    let mut refresh_ms = None;
    for line in lines {
        if let Some((name, value)) = line.split_once(':') {
            if name.trim().eq_ignore_ascii_case("x-refresh-ms") {
                refresh_ms = value.trim().parse::<u64>().ok();
            }
        }
    }
    let value = serde_json::from_slice(&response[split + 4..]).ok()?;
    Some((value, refresh_ms))
}

fn shorten(text: &str, max_chars: usize) -> String {
    if text.chars().count() <= max_chars {
        return text.to_string();
    }
    let mut out: String = text.chars().take(max_chars).collect();
    out.push('…');
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn describes_a_connected_payload() {
        let payload = json!({
            "cluster": {"connected": true, "gpu_idle": 23, "gpu_online": 42, "gpu_stranded": 4},
            "jobs": [
                {"is_mine": true, "status": "RUNNING"},
                {"is_mine": true, "status": "PENDING"},
                {"is_mine": true, "status": "PENDING"},
                {"is_mine": false, "status": "RUNNING"}
            ]
        });
        let (title, tooltip) = describe(&payload);
        assert_eq!(title, "23");
        assert!(tooltip.contains("空闲 GPU 23/42（4 张缺 CPU）"));
        assert!(tooltip.contains("运行 1 · 排队 2"));
    }

    #[test]
    fn describes_a_disconnected_payload() {
        let payload = json!({"cluster": {"connected": false, "data_error": "SSH command failed (255): Permission denied"}});
        let (title, tooltip) = describe(&payload);
        assert_eq!(title, "—");
        assert!(tooltip.contains("Permission denied"));
    }

    #[test]
    fn parses_only_successful_http_responses() {
        let ok = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nX-Refresh-Ms: 15000\r\n\r\n{\"refresh_ms\": 30000}";
        let (val, header_ms) = parse_response_with_refresh(ok).unwrap();
        assert_eq!(val["refresh_ms"], 30000);
        assert_eq!(header_ms, Some(15000));
        assert!(parse_response(b"HTTP/1.1 404 Not Found\r\n\r\n{}").is_none());
        assert!(parse_response(b"garbage").is_none());
    }

    #[test]
    fn shortens_long_text_on_character_boundaries() {
        assert_eq!(shorten("未连接到集群", 3), "未连接…");
        assert_eq!(shorten("ok", 3), "ok");
    }
}
