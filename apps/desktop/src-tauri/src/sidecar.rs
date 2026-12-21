//! Start, watch and stop the Python core (`watchmadar-core`).
//!
//! Protocol (see core/watchmadar/cli.py, `--sidecar`): once listening, the
//! core prints one line `WATCHMADAR_READY {json}` with its URL and file
//! locations. It exits by itself when its stdin closes, which happens when
//! this app exits for any reason, so no orphaned collector is left behind.

#[cfg(any(feature = "embedded-sidecar", test))]
use std::fmt::Write as _;
#[cfg(any(feature = "embedded-sidecar", test))]
use std::fs::{self, File};
#[cfg(any(feature = "embedded-sidecar", test))]
use std::io::{self, BufReader, Read, Write};
use std::path::Path;
#[cfg(any(feature = "embedded-sidecar", test))]
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
#[cfg(any(feature = "embedded-sidecar", test))]
use std::sync::atomic::AtomicU64;
use std::sync::Mutex;

use serde::Deserialize;
#[cfg(any(feature = "embedded-sidecar", test))]
use sha2::{Digest, Sha256};
use tauri::{AppHandle, Manager, Runtime, Url, Webview};
use tauri_plugin_shell::process::{CommandChild, CommandEvent};
use tauri_plugin_shell::ShellExt;

use crate::MAIN_WINDOW;

#[cfg(all(feature = "embedded-sidecar", not(debug_assertions), dev))]
compile_error!(
    "Release embedded-sidecar builds must also enable `tauri/custom-protocol` so the startup UI is embedded."
);

#[cfg(feature = "embedded-sidecar")]
mod embedded {
    include!(concat!(env!("OUT_DIR"), "/embedded_sidecar.rs"));
}

/// Name in `bundle.externalBin`, without the target-triple suffix.
const SIDECAR: &str = "watchmadar-core";
const READY_PREFIX: &str = "WATCHMADAR_READY ";
/// First port to try (the core moves up if it is taken). A stable port keeps
/// the page's origin, and with it the page's saved preferences, the same.
const FIRST_PORT: &str = "8766";
/// Lines of core output kept for the error message if it dies.
const KEEP_LINES: usize = 12;
#[cfg(any(feature = "embedded-sidecar", test))]
const CACHE_PREFIX: &str = "watchmadar-core-";
#[cfg(feature = "embedded-sidecar")]
const SPAWN_RETRY_DELAYS_MS: &[u64] = &[100, 200, 400, 800, 1000];
#[cfg(any(feature = "embedded-sidecar", test))]
static TEMP_NONCE: AtomicU64 = AtomicU64::new(0);

#[derive(Clone, Debug, Deserialize)]
pub struct Ready {
    pub url: String,
    pub port: u16,
    pub version: String,
    pub settings_file: String,
    pub data_dir: String,
}

impl Ready {
    /// The folder holding `settings.local.json`.
    pub fn settings_folder(&self) -> Option<String> {
        Path::new(&self.settings_file)
            .parent()
            .map(|folder| folder.to_string_lossy().into_owned())
            .or_else(|| Some(self.data_dir.clone()))
    }
}

#[derive(Default)]
pub struct CoreState {
    ready: Mutex<Option<Ready>>,
    child: Mutex<Option<CommandChild>>,
    error: Mutex<Option<String>>,
    stopping: AtomicBool,
}

pub fn ready<R: Runtime>(app: &AppHandle<R>) -> Option<Ready> {
    app.state::<CoreState>().ready.lock().ok()?.clone()
}

#[cfg(not(feature = "embedded-sidecar"))]
pub fn start(app: AppHandle) {
    let command = match app.shell().sidecar(SIDECAR) {
        Ok(command) => command.args(["--sidecar", "--port", FIRST_PORT]),
        Err(err) => return fail(&app, &format!("找不到后台服务 {SIDECAR} / sidecar not found: {err}")),
    };
    let (events, child) = match command.spawn() {
        Ok(spawned) => spawned,
        Err(err) => return fail(&app, &format!("无法启动后台服务 {SIDECAR} / could not start: {err}")),
    };
    if !store_child_or_stop(&app, child) {
        return;
    }
    tauri::async_runtime::spawn(watch_events(app, events));
}

#[cfg(feature = "embedded-sidecar")]
pub fn start(app: AppHandle) {
    tauri::async_runtime::spawn(async move {
        let app_for_init = app.clone();
        let spawned = tauri::async_runtime::spawn_blocking(move || {
            let sidecar_path = prepare_embedded_sidecar(&app_for_init)?;
            if app_for_init.state::<CoreState>().stopping.load(Ordering::SeqCst) {
                return Ok(None);
            }
            spawn_extracted_with_retry(&app_for_init, &sidecar_path).map(Some)
        })
        .await;

        let (events, child) = match spawned {
            Ok(Ok(Some(pair))) => pair,
            Ok(Ok(None)) => return,
            Ok(Err(err)) => {
                if !app.state::<CoreState>().stopping.load(Ordering::SeqCst) {
                    fail(&app, &err);
                }
                return;
            }
            Err(err) => {
                if !app.state::<CoreState>().stopping.load(Ordering::SeqCst) {
                    fail(
                        &app,
                        &format!("准备内置后台服务失败 / failed to prepare embedded sidecar: {err}"),
                    );
                }
                return;
            }
        };

        if !store_child_or_stop(&app, child) {
            return;
        }
        watch_events(app, events).await;
    });
}

fn store_child_or_stop<R: Runtime>(app: &AppHandle<R>, child: CommandChild) -> bool {
    let state = app.state::<CoreState>();
    let mut slot = match state.child.lock() {
        Ok(slot) => slot,
        Err(_) => {
            let _ = child.kill();
            return false;
        }
    };
    if state.stopping.load(Ordering::SeqCst) {
        drop(slot);
        let _ = child.kill();
        return false;
    }
    *slot = Some(child);
    true
}

async fn watch_events(app: AppHandle, mut events: tauri::async_runtime::Receiver<CommandEvent>) {
    let mut recent: Vec<String> = Vec::new();
    while let Some(event) = events.recv().await {
        match event {
            CommandEvent::Stdout(bytes) => {
                for line in String::from_utf8_lossy(&bytes).lines() {
                    match line.strip_prefix(READY_PREFIX) {
                        Some(json) => match serde_json::from_str::<Ready>(json) {
                            Ok(ready) => on_ready(&app, ready),
                            Err(err) => remember(&mut recent, format!("unreadable READY line: {err}")),
                        },
                        None => remember(&mut recent, line.to_string()),
                    }
                }
            }
            CommandEvent::Stderr(bytes) => {
                for line in String::from_utf8_lossy(&bytes).lines() {
                    remember(&mut recent, line.to_string());
                }
            }
            CommandEvent::Error(err) => remember(&mut recent, err),
            CommandEvent::Terminated(status) => {
                if !app.state::<CoreState>().stopping.load(Ordering::SeqCst) {
                    let code = status.code.map_or_else(|| "signal".to_string(), |code| code.to_string());
                    fail(
                        &app,
                        &format!("后台服务意外退出 / the collector exited (code {code})\n\n{}", recent.join("\n")),
                    );
                }
                break;
            }
            _ => {}
        }
    }
}

#[cfg(feature = "embedded-sidecar")]
fn prepare_embedded_sidecar(app: &AppHandle) -> Result<PathBuf, String> {
    let mut candidates = Vec::new();
    if let Ok(local_data) = app.path().app_local_data_dir() {
        candidates.push(local_data.join("sidecar"));
    }
    candidates.push(std::env::temp_dir().join("watchmadar-sidecar"));

    let mut errors = Vec::new();
    for dir in candidates {
        match ensure_extracted_sidecar(
            &dir,
            env!("CARGO_PKG_VERSION"),
            embedded::SIDECAR_SHA256,
            embedded::SIDECAR_LEN,
            || embedded::SIDECAR_BYTES,
        ) {
            Ok(path) => return Ok(path),
            Err(err) => errors.push(format!("{}: {err}", dir.display())),
        }
    }
    Err(format!(
        "无法解压内置后台服务 {SIDECAR} / could not extract embedded sidecar:\n{}",
        errors.join("\n")
    ))
}

#[cfg(feature = "embedded-sidecar")]
fn spawn_extracted_with_retry(
    app: &AppHandle,
    sidecar_path: &Path,
) -> Result<(tauri::async_runtime::Receiver<CommandEvent>, CommandChild), String> {
    let mut attempt = 0usize;
    loop {
        if app.state::<CoreState>().stopping.load(Ordering::SeqCst) {
            return Err("stopping".to_string());
        }
        let result = app
            .shell()
            .command(sidecar_path)
            .args(["--sidecar", "--port", FIRST_PORT])
            .spawn();
        match result {
            Ok(spawned) => return Ok(spawned),
            Err(err) => {
                let message = err.to_string();
                if attempt < SPAWN_RETRY_DELAYS_MS.len() && is_retryable_spawn_error(&message) {
                    let delay = SPAWN_RETRY_DELAYS_MS[attempt];
                    attempt += 1;
                    std::thread::sleep(std::time::Duration::from_millis(delay));
                    continue;
                }
                return Err(format!("无法启动后台服务 {SIDECAR} / could not start: {message}"));
            }
        }
    }
}

/// File name of the cached sidecar binary inside the per-user cache folder.
#[cfg(any(feature = "embedded-sidecar", test))]
fn cached_sidecar_name(version: &str, sha256_hex: &str) -> String {
    let short = &sha256_hex[..12.min(sha256_hex.len())];
    format!("{CACHE_PREFIX}{version}-{short}{}", std::env::consts::EXE_SUFFIX)
}

#[cfg(any(feature = "embedded-sidecar", test))]
fn sha256_hex_from_reader(mut reader: impl Read) -> io::Result<String> {
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 64 * 1024];
    loop {
        let n = reader.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    let digest = hasher.finalize();
    let mut out = String::with_capacity(digest.len() * 2);
    for byte in digest {
        let _ = write!(&mut out, "{byte:02x}");
    }
    Ok(out)
}

#[cfg(any(feature = "embedded-sidecar", test))]
fn sha256_file(path: &Path) -> io::Result<String> {
    sha256_hex_from_reader(BufReader::new(File::open(path)?))
}

#[cfg(any(feature = "embedded-sidecar", test))]
fn is_valid_cached_file(path: &Path, expected_len: u64, expected_sha256: &str) -> bool {
    let Ok(meta) = fs::metadata(path) else {
        return false;
    };
    if !meta.is_file() || meta.len() != expected_len {
        return false;
    }
    sha256_file(path).is_ok_and(|digest| digest.eq_ignore_ascii_case(expected_sha256))
}

/// Reuse a verified cached copy without touching `bytes()`, or atomically
/// extract a fresh copy and prune stale sidecar versions.
#[cfg(any(feature = "embedded-sidecar", test))]
fn ensure_extracted_sidecar<F>(
    cache_dir: &Path,
    version: &str,
    expected_sha256: &str,
    expected_len: u64,
    bytes: F,
) -> io::Result<PathBuf>
where
    F: FnOnce() -> &'static [u8],
{
    let target = cache_dir.join(cached_sidecar_name(version, expected_sha256));
    if is_valid_cached_file(&target, expected_len, expected_sha256) {
        cleanup_stale_sidecars(cache_dir, &target);
        return Ok(target);
    }

    fs::create_dir_all(cache_dir)?;
    let nonce = TEMP_NONCE.fetch_add(1, Ordering::Relaxed);
    let short = &expected_sha256[..12.min(expected_sha256.len())];
    let tmp = cache_dir.join(format!(
        "{CACHE_PREFIX}{version}-{short}.{}.{nonce}.tmp",
        std::process::id()
    ));

    let write_result = (|| -> io::Result<()> {
        let mut file = File::create(&tmp)?;
        file.write_all(bytes())?;
        file.flush()?;
        Ok(())
    })();
    if let Err(err) = write_result {
        let _ = fs::remove_file(&tmp);
        return Err(err);
    }

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if let Err(err) = fs::set_permissions(&tmp, fs::Permissions::from_mode(0o755)) {
            let _ = fs::remove_file(&tmp);
            return Err(err);
        }
    }

    if target.exists() {
        let _ = fs::remove_file(&target);
    }
    if let Err(err) = fs::rename(&tmp, &target) {
        let _ = fs::remove_file(&tmp);
        if is_valid_cached_file(&target, expected_len, expected_sha256) {
            cleanup_stale_sidecars(cache_dir, &target);
            return Ok(target);
        }
        return Err(err);
    }

    cleanup_stale_sidecars(cache_dir, &target);
    Ok(target)
}

#[cfg(any(feature = "embedded-sidecar", test))]
fn cleanup_stale_sidecars(cache_dir: &Path, keep: &Path) {
    let keep_name = keep.file_name();
    let Ok(entries) = fs::read_dir(cache_dir) else {
        return;
    };
    for entry in entries.flatten() {
        let name = entry.file_name();
        if Some(name.as_os_str()) == keep_name {
            continue;
        }
        if name.to_string_lossy().starts_with(CACHE_PREFIX) {
            let _ = fs::remove_file(entry.path());
        }
    }
}

/// Antivirus real-time scanning on Windows can momentarily hold a newly written
/// executable with ERROR_SHARING_VIOLATION (32) right before CreateProcess.
#[cfg(any(feature = "embedded-sidecar", test))]
fn is_retryable_spawn_error(message: &str) -> bool {
    let lower = message.to_ascii_lowercase();
    lower.contains("os error 32")
        || lower.contains("os error 33")
        || lower.contains("os error 26")
        || lower.contains("being used by another process")
        || lower.contains("text file busy")
}

/// Called when the app exits: stop the core. Should a forced kill leave the
/// frozen core's inner process behind, it still exits once our end of its
/// stdin closes, which the OS does as this process ends.
pub fn stop<R: Runtime>(app: &AppHandle<R>) {
    let state = app.state::<CoreState>();
    state.stopping.store(true, Ordering::SeqCst);
    let child = state.child.lock().ok().and_then(|mut slot| slot.take());
    if let Some(child) = child {
        let _ = child.kill();
    }
}

/// Show a start-up failure again on the start-up page once it has loaded.
pub fn replay_error<R: Runtime>(webview: &Webview<R>) {
    let error = webview.app_handle().state::<CoreState>().error.lock().ok().and_then(|e| e.clone());
    if let Some(message) = error {
        let _ = webview.eval(error_script(&message));
    }
}

fn on_ready(app: &AppHandle, ready: Ready) {
    eprintln!("[madar-desktop] core {} ready at {}", ready.version, ready.url);
    let url = ready.url.clone();
    if let Ok(mut slot) = app.state::<CoreState>().ready.lock() {
        *slot = Some(ready);
    }
    if let (Some(window), Ok(parsed)) = (app.get_webview_window(MAIN_WINDOW), Url::parse(&url)) {
        let _ = window.navigate(parsed);
    }
    crate::status::poke(false);
}

fn fail(app: &AppHandle, message: &str) {
    eprintln!("[madar-desktop] {message}");
    if let Ok(mut slot) = app.state::<CoreState>().error.lock() {
        *slot = Some(message.to_string());
    }
    if let Some(window) = app.get_webview_window(MAIN_WINDOW) {
        // Only the start-up page defines showStartupError; the dashboard shows
        // its own "disconnected" state when the core goes away.
        let _ = window.eval(error_script(message));
    }
    crate::status::show_error(app, message);
}

fn error_script(message: &str) -> String {
    let quoted = serde_json::to_string(message).unwrap_or_else(|_| "\"\"".to_string());
    format!("window.showStartupError && window.showStartupError({quoted})")
}

fn remember(recent: &mut Vec<String>, line: String) {
    if line.trim().is_empty() {
        return;
    }
    if recent.len() == KEEP_LINES {
        recent.remove(0);
    }
    recent.push(line);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_the_ready_line_the_core_prints() {
        let line = r#"WATCHMADAR_READY {"url": "http://127.0.0.1:8766", "port": 8766, "pid": 42, "version": "1.1.0", "settings_file": "/Users/me/Library/Application Support/MadarDashboard/settings.local.json", "data_dir": "/Users/me/Library/Application Support/MadarDashboard"}"#;
        let ready: Ready = serde_json::from_str(line.strip_prefix(READY_PREFIX).unwrap()).unwrap();
        assert_eq!(ready.port, 8766);
        assert_eq!(
            ready.settings_folder().as_deref(),
            Some("/Users/me/Library/Application Support/MadarDashboard")
        );
    }

    #[test]
    fn keeps_only_the_last_lines() {
        let mut recent = Vec::new();
        for i in 0..20 {
            remember(&mut recent, format!("line {i}"));
        }
        assert_eq!(recent.len(), KEEP_LINES);
        assert_eq!(recent.last().map(String::as_str), Some("line 19"));
    }

    #[test]
    fn error_script_escapes_the_message() {
        assert_eq!(
            error_script("a \"quoted\"\nline"),
            r#"window.showStartupError && window.showStartupError("a \"quoted\"\nline")"#
        );
    }

    fn temp_test_dir(label: &str) -> PathBuf {
        let seq = TEMP_NONCE.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "watchmadar-test-{label}-{}-{seq}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn cached_sidecar_name_uses_version_and_short_hash() {
        let name = cached_sidecar_name("1.1.3", "0123456789abcdef9999");
        assert_eq!(
            name,
            format!("watchmadar-core-1.1.3-0123456789ab{}", std::env::consts::EXE_SUFFIX)
        );
    }

    #[test]
    fn extracts_once_then_reuses_valid_cache_without_touching_payload() {
        const PAYLOAD: &[u8] = b"fake-watchmadar-core-binary-payload";
        let digest = sha256_hex_from_reader(PAYLOAD).unwrap();
        let dir = temp_test_dir("extract-reuse");

        let first = ensure_extracted_sidecar(&dir, "1.1.3", &digest, PAYLOAD.len() as u64, || PAYLOAD).unwrap();
        assert_eq!(fs::read(&first).unwrap(), PAYLOAD);

        let second = ensure_extracted_sidecar(&dir, "1.1.3", &digest, PAYLOAD.len() as u64, || {
            panic!("warm cache hit must not touch embedded bytes")
        })
        .unwrap();
        assert_eq!(first, second);

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn reextracts_corrupted_cache_and_prunes_stale_versions() {
        const PAYLOAD: &[u8] = b"valid-sidecar-bytes-v2";
        let digest = sha256_hex_from_reader(PAYLOAD).unwrap();
        let dir = temp_test_dir("reextract-prune");

        let stale = dir.join(cached_sidecar_name("1.1.2", "aaaaaaaaaaaa0000"));
        let unrelated = dir.join("keep-me.txt");
        fs::write(&stale, b"old-version").unwrap();
        fs::write(&unrelated, b"unrelated").unwrap();

        let target = dir.join(cached_sidecar_name("1.1.3", &digest));
        fs::write(&target, b"corrupted").unwrap();

        let extracted = ensure_extracted_sidecar(&dir, "1.1.3", &digest, PAYLOAD.len() as u64, || PAYLOAD).unwrap();
        assert_eq!(extracted, target);
        assert_eq!(fs::read(&extracted).unwrap(), PAYLOAD);
        assert!(!stale.exists(), "older sidecar version should be cleaned up");
        assert!(unrelated.exists(), "unrelated files in cache dir must remain untouched");

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn detects_retryable_spawn_errors() {
        assert!(is_retryable_spawn_error("The process cannot access the file because it is being used by another process. (os error 32)"));
        assert!(is_retryable_spawn_error("Text file busy (os error 26)"));
        assert!(!is_retryable_spawn_error("Access is denied. (os error 5)"));
    }

    #[cfg(feature = "embedded-sidecar")]
    #[test]
    fn embedded_sidecar_matches_compile_time_digest_and_extracts() {
        assert_eq!(embedded::SIDECAR_BYTES.len() as u64, embedded::SIDECAR_LEN);
        assert!(embedded::SIDECAR_LEN > 0);
        let actual = sha256_hex_from_reader(embedded::SIDECAR_BYTES).unwrap();
        assert_eq!(actual, embedded::SIDECAR_SHA256);

        let dir = temp_test_dir("embedded-real");
        let extracted = ensure_extracted_sidecar(
            &dir,
            env!("CARGO_PKG_VERSION"),
            embedded::SIDECAR_SHA256,
            embedded::SIDECAR_LEN,
            || embedded::SIDECAR_BYTES,
        )
        .unwrap();
        assert!(is_valid_cached_file(&extracted, embedded::SIDECAR_LEN, embedded::SIDECAR_SHA256));
        #[cfg(windows)]
        assert_eq!(&fs::read(&extracted).unwrap()[..2], b"MZ");

        let _ = fs::remove_dir_all(&dir);
    }
}
