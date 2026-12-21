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

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum TrayBadge {
    Available,
    Full,
    Offline,
}

impl TrayBadge {
    fn rgb(self) -> [u8; 3] {
        match self {
            Self::Available => [0x38, 0xd6, 0xa1],
            Self::Full => [0xff, 0xb4, 0x6a],
            Self::Offline => [0xff, 0x7e, 0x8b],
        }
    }
}

/// Wakes the status thread early; `true` asks the core for a fresh probe.
static WAKE: OnceLock<Mutex<mpsc::Sender<bool>>> = OnceLock::new();
static LAST_BADGE: OnceLock<Mutex<Option<TrayBadge>>> = OnceLock::new();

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
        let mut last_event_seq: u64 = 0;
        loop {
            let wait_ms = match sidecar::ready(&app) {
                Some(ready) => {
                    // When auto-refresh is paused (0 ms), check /api/settings rather than
                    // /api/metrics so we never trigger an SSH probe while paused.
                    let interval = if last_interval == Some(0) && !force {
                        let current = refresh_interval_ms(ready.port).unwrap_or(0);
                        if current > 0 {
                            update(&app, ready.port, false, &mut last_event_seq).unwrap_or(current)
                        } else {
                            0
                        }
                    } else {
                        update(&app, ready.port, force, &mut last_event_seq)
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
    set_tray(
        app,
        "!",
        &format!("Madar HPC Monitor\n{}", shorten(first_line, 120)),
        TrayBadge::Offline,
    );
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct ResponseHeaders {
    refresh_ms: Option<u64>,
    latest_event_seq: Option<u64>,
}

fn update<R: Runtime>(app: &AppHandle<R>, port: u16, force: bool, last_event_seq: &mut u64) -> Option<u64> {
    let path = if force { "/api/metrics?force=1" } else { "/api/metrics" };
    let (payload, headers) = match get_json_with_headers(port, path) {
        Some((payload, hdrs)) => (Some(payload), hdrs),
        None => (None, ResponseHeaders::default()),
    };
    let (title, tooltip, badge) = match payload.as_ref() {
        Some(data) => describe(data),
        None => (
            "—".to_string(),
            "Madar HPC Monitor\n后台服务无响应 / collector not responding".to_string(),
            TrayBadge::Offline,
        ),
    };
    set_tray(app, &title, &tooltip, badge);
    if let Some(seq) = headers.latest_event_seq {
        if seq > *last_event_seq {
            deliver_pending_events(port, last_event_seq, seq);
        }
    }
    headers.refresh_ms
}

fn deliver_pending_events(port: u16, last_event_seq: &mut u64, hint_seq: u64) {
    let path = format!("/api/events?since={}", *last_event_seq);
    let Some(body) = get_json(port, &path) else {
        return;
    };
    for (title, text) in extract_event_notifications(&body) {
        crate::notify::send(&title, &text);
    }
    *last_event_seq = body["latest_seq"].as_u64().unwrap_or(hint_seq).max(*last_event_seq);
}

fn extract_event_notifications(body: &Value) -> Vec<(String, String)> {
    let mut notes = Vec::new();
    let Some(events) = body["events"].as_array() else {
        return notes;
    };
    for ev in events {
        let title = ev["title_zh"]
            .as_str()
            .filter(|s| !s.is_empty())
            .or_else(|| ev["title_en"].as_str())
            .unwrap_or("Madar HPC Monitor");
        let text = ev["body_zh"]
            .as_str()
            .filter(|s| !s.is_empty())
            .or_else(|| ev["body_en"].as_str())
            .unwrap_or("");
        if !text.is_empty() {
            notes.push((title.to_string(), text.to_string()));
        }
    }
    notes
}

fn format_eta(seconds: i64) -> String {
    let s = seconds.max(0);
    if s < 60 {
        return "<1m".to_string();
    }
    let mins = s / 60;
    if mins < 60 {
        return format!("{mins}m");
    }
    let hrs = mins / 60;
    let rem_m = mins % 60;
    if hrs < 24 {
        return if rem_m > 0 { format!("{hrs}h {rem_m}m") } else { format!("{hrs}h") };
    }
    let days = hrs / 24;
    let rem_h = hrs % 24;
    if rem_h > 0 { format!("{days}d {rem_h}h") } else { format!("{days}d") }
}

/// Menu-bar title, tooltip and status badge for a `/api/metrics` payload.
pub(crate) fn describe(payload: &Value) -> (String, String, TrayBadge) {
    let cluster = &payload["cluster"];
    if !cluster["connected"].as_bool().unwrap_or(false) {
        let reason = cluster["data_error"].as_str().unwrap_or("");
        return (
            "—".to_string(),
            format!("Madar HPC · 未连接 / disconnected\n{}", shorten(reason, 120)),
            TrayBadge::Offline,
        );
    }
    let idle = cluster["gpu_idle"].as_i64().unwrap_or(0);
    let online = cluster["gpu_online"].as_i64().unwrap_or(0);
    let stranded = cluster["gpu_stranded"].as_i64().unwrap_or(0);
    let usable_idle = (idle - stranded).max(0);
    let badge = if usable_idle > 0 { TrayBadge::Available } else { TrayBadge::Full };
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
    let short_note = if stranded > 0 {
        format!("（{stranded} 张受限）")
    } else if idle == 0 {
        cluster["next_gpu_free_seconds"]
            .as_i64()
            .map(|secs| format!(" · 最早释放 ≤ {}", format_eta(secs)))
            .unwrap_or_default()
    } else {
        String::new()
    };
    let en_eta = if idle == 0 {
        cluster["next_gpu_free_seconds"]
            .as_i64()
            .map(|secs| format!(" (next ≤ {})", format_eta(secs)))
            .unwrap_or_default()
    } else {
        String::new()
    };
    (
        idle.to_string(),
        format!(
            "Madar HPC · 空闲 GPU {idle}/{online}{short_note}\n我的任务：运行 {running} · 排队 {pending}\nIdle GPUs {idle}/{online}{en_eta} · my jobs {running} running, {pending} pending"
        ),
        badge,
    )
}

fn badged_tray_icon(badge: TrayBadge) -> Option<tauri::image::Image<'static>> {
    static BASE: OnceLock<(Vec<u8>, u32, u32)> = OnceLock::new();
    let (base_rgba, width, height) = BASE.get_or_init(|| {
        let img = tauri::image::Image::from_bytes(include_bytes!("../icons/tray.png"))
            .expect("valid bundled tray.png");
        (img.rgba().to_vec(), img.width(), img.height())
    });
    if *width == 0 || *height == 0 {
        return None;
    }
    let mut rgba = base_rgba.clone();
    paint_badge_dot(&mut rgba, *width, *height, badge.rgb());
    Some(tauri::image::Image::new_owned(rgba, *width, *height))
}

fn paint_badge_dot(rgba: &mut [u8], width: u32, height: u32, color: [u8; 3]) {
    let min_dim = width.min(height) as f32;
    let cx = width as f32 * 0.77;
    let cy = height as f32 * 0.77;
    let r_outer = (min_dim * 0.22).max(3.0);
    let ring = (min_dim * 0.055).max(1.0);
    let r_inner = (r_outer - ring).max(1.5);
    let halo = [0x08_u8, 0x13_u8, 0x1f_u8];

    let x0 = ((cx - r_outer - 1.5).floor().max(0.0)) as u32;
    let x1 = ((cx + r_outer + 1.5).ceil().min(width as f32 - 1.0)) as u32;
    let y0 = ((cy - r_outer - 1.5).floor().max(0.0)) as u32;
    let y1 = ((cy + r_outer + 1.5).ceil().min(height as f32 - 1.0)) as u32;

    for y in y0..=y1 {
        for x in x0..=x1 {
            let dx = x as f32 + 0.5 - cx;
            let dy = y as f32 + 0.5 - cy;
            let dist = (dx * dx + dy * dy).sqrt();
            let outer_cov = (r_outer + 0.5 - dist).clamp(0.0, 1.0);
            if outer_cov <= 0.0 {
                continue;
            }
            let inner_cov = (r_inner + 0.5 - dist).clamp(0.0, 1.0);
            let src = [
                (halo[0] as f32 * (1.0 - inner_cov) + color[0] as f32 * inner_cov).round() as u8,
                (halo[1] as f32 * (1.0 - inner_cov) + color[1] as f32 * inner_cov).round() as u8,
                (halo[2] as f32 * (1.0 - inner_cov) + color[2] as f32 * inner_cov).round() as u8,
            ];
            let idx = ((y * width + x) * 4) as usize;
            let dst_a = rgba[idx + 3] as f32 / 255.0;
            let out_a = outer_cov + dst_a * (1.0 - outer_cov);
            if out_a > 0.0 {
                for c in 0..3 {
                    let blended = (src[c] as f32 * outer_cov + rgba[idx + c] as f32 * dst_a * (1.0 - outer_cov)) / out_a;
                    rgba[idx + c] = blended.round().clamp(0.0, 255.0) as u8;
                }
                rgba[idx + 3] = (out_a * 255.0).round().clamp(0.0, 255.0) as u8;
            }
        }
    }
}

fn set_tray<R: Runtime>(app: &AppHandle<R>, title: &str, tooltip: &str, badge: TrayBadge) {
    if let Some(tray) = app.tray_by_id(TRAY_ID) {
        let _ = tray.set_tooltip(Some(tooltip));
        // macOS shows the live count next to the template icon; Windows and Linux
        // do not support tray titles, so tint a corner status dot on the icon instead.
        #[cfg(target_os = "macos")]
        {
            let _ = badge;
            let _ = tray.set_title(Some(title));
        }
        #[cfg(not(target_os = "macos"))]
        {
            let _ = title;
            let slot = LAST_BADGE.get_or_init(|| Mutex::new(None));
            if let Ok(mut prev) = slot.lock() {
                if *prev != Some(badge) {
                    if let Some(icon) = badged_tray_icon(badge) {
                        let _ = tray.set_icon(Some(icon));
                        *prev = Some(badge);
                    }
                }
            }
        }
    }
}

fn refresh_interval_ms(port: u16) -> Option<u64> {
    get_json(port, "/api/settings")?["refresh_ms"].as_u64()
}

fn get_json(port: u16, path: &str) -> Option<Value> {
    get_json_with_headers(port, path).map(|(value, _)| value)
}

fn get_json_with_headers(port: u16, path: &str) -> Option<(Value, ResponseHeaders)> {
    let address = SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = TcpStream::connect_timeout(&address, Duration::from_secs(2)).ok()?;
    // A probe can take a while: the SSH timeout is up to 60 s, plus the queries.
    stream.set_read_timeout(Some(Duration::from_secs(120))).ok()?;
    let request = format!(
        "GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAccept: application/json\r\nX-WatchMadar-Client: desktop\r\nConnection: close\r\n\r\n"
    );
    stream.write_all(request.as_bytes()).ok()?;
    let mut response = Vec::new();
    stream.read_to_end(&mut response).ok()?;
    parse_response_with_headers(&response)
}

fn parse_response_with_headers(response: &[u8]) -> Option<(Value, ResponseHeaders)> {
    let split = response.windows(4).position(|window| window == b"\r\n\r\n")?;
    let head = std::str::from_utf8(&response[..split]).ok()?;
    let mut lines = head.lines();
    let status_ok = lines.next()?.split_whitespace().nth(1) == Some("200");
    if !status_ok {
        return None;
    }
    let mut headers = ResponseHeaders::default();
    for line in lines {
        if let Some((name, value)) = line.split_once(':') {
            let trimmed_name = name.trim();
            if trimmed_name.eq_ignore_ascii_case("x-refresh-ms") {
                headers.refresh_ms = value.trim().parse::<u64>().ok();
            } else if trimmed_name.eq_ignore_ascii_case("x-latest-event-seq") {
                headers.latest_event_seq = value.trim().parse::<u64>().ok();
            }
        }
    }
    let value = serde_json::from_slice(&response[split + 4..]).ok()?;
    Some((value, headers))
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
        let (title, tooltip, badge) = describe(&payload);
        assert_eq!(title, "23");
        assert_eq!(badge, TrayBadge::Available);
        assert!(tooltip.contains("空闲 GPU 23/42（4 张受限）"));
        assert!(tooltip.contains("运行 1 · 排队 2"));
    }

    #[test]
    fn describes_a_full_cluster_with_next_free_eta() {
        let payload = json!({
            "cluster": {"connected": true, "gpu_idle": 0, "gpu_online": 56, "gpu_stranded": 0, "next_gpu_free_seconds": 2730},
            "jobs": []
        });
        let (title, tooltip, badge) = describe(&payload);
        assert_eq!(title, "0");
        assert_eq!(badge, TrayBadge::Full);
        assert!(tooltip.contains("最早释放 ≤ 45m"));
        assert!(tooltip.contains("(next ≤ 45m)"));
    }

    #[test]
    fn describes_a_disconnected_payload() {
        let payload = json!({"cluster": {"connected": false, "data_error": "SSH command failed (255): Permission denied"}});
        let (title, tooltip, badge) = describe(&payload);
        assert_eq!(title, "—");
        assert_eq!(badge, TrayBadge::Offline);
        assert!(tooltip.contains("Permission denied"));
    }

    #[test]
    fn renders_badged_tray_icons_with_status_colors() {
        let avail = badged_tray_icon(TrayBadge::Available).expect("available icon");
        let offline = badged_tray_icon(TrayBadge::Offline).expect("offline icon");
        assert_eq!((avail.width(), avail.height()), (offline.width(), offline.height()));
        let cx = (avail.width() as f32 * 0.77).floor() as u32;
        let cy = (avail.height() as f32 * 0.77).floor() as u32;
        let idx = ((cy * avail.width() + cx) * 4) as usize;
        assert_eq!(&avail.rgba()[idx..idx + 3], &[0x38, 0xd6, 0xa1]);
        assert_eq!(&offline.rgba()[idx..idx + 3], &[0xff, 0x7e, 0x8b]);
    }

    #[test]
    fn parses_only_successful_http_responses() {
        let ok = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nX-Refresh-Ms: 15000\r\nX-Latest-Event-Seq: 7\r\n\r\n{\"refresh_ms\": 30000}";
        let (val, hdrs) = parse_response_with_headers(ok).unwrap();
        assert_eq!(val["refresh_ms"], 30000);
        assert_eq!(hdrs.refresh_ms, Some(15000));
        assert_eq!(hdrs.latest_event_seq, Some(7));
        assert!(parse_response_with_headers(b"HTTP/1.1 404 Not Found\r\n\r\n{}").is_none());
        assert!(parse_response_with_headers(b"garbage").is_none());
    }

    #[test]
    fn extracts_non_empty_notification_events() {
        let payload = json!({
            "ok": true,
            "latest_seq": 2,
            "events": [
                {"title_zh": "▶ 任务已上机", "body_zh": "llama-ft 已在 gpu-01 启动"},
                {"title_zh": "", "title_en": "Fallback Title", "body_zh": "", "body_en": "English body"}
            ]
        });
        let notes = extract_event_notifications(&payload);
        assert_eq!(
            notes,
            vec![
                ("▶ 任务已上机".to_string(), "llama-ft 已在 gpu-01 启动".to_string()),
                ("Fallback Title".to_string(), "English body".to_string()),
            ]
        );
    }

    #[test]
    fn shortens_long_text_on_character_boundaries() {
        assert_eq!(shorten("未连接到集群", 3), "未连接…");
        assert_eq!(shorten("ok", 3), "ok");
    }
}
