//! Start, watch and stop the Python core (`watchmadar-core`).
//!
//! Protocol (see core/watchmadar/cli.py, `--sidecar`): once listening, the
//! core prints one line `WATCHMADAR_READY {json}` with its URL and file
//! locations. It exits by itself when its stdin closes, which happens when
//! this app exits for any reason, so no orphaned collector is left behind.

use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;

use serde::Deserialize;
use tauri::{AppHandle, Manager, Runtime, Url, Webview};
use tauri_plugin_shell::process::{CommandChild, CommandEvent};
use tauri_plugin_shell::ShellExt;

use crate::MAIN_WINDOW;

/// Name in `bundle.externalBin`, without the target-triple suffix.
const SIDECAR: &str = "watchmadar-core";
const READY_PREFIX: &str = "WATCHMADAR_READY ";
/// First port to try (the core moves up if it is taken). A stable port keeps
/// the page's origin, and with it the page's saved preferences, the same.
const FIRST_PORT: &str = "8766";
/// Lines of core output kept for the error message if it dies.
const KEEP_LINES: usize = 12;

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

pub fn start(app: AppHandle) {
    let command = match app.shell().sidecar(SIDECAR) {
        Ok(command) => command.args(["--sidecar", "--port", FIRST_PORT]),
        Err(err) => return fail(&app, &format!("找不到后台服务 {SIDECAR} / sidecar not found: {err}")),
    };
    let (mut events, child) = match command.spawn() {
        Ok(spawned) => spawned,
        Err(err) => return fail(&app, &format!("无法启动后台服务 {SIDECAR} / could not start: {err}")),
    };
    if let Ok(mut slot) = app.state::<CoreState>().child.lock() {
        *slot = Some(child);
    }

    tauri::async_runtime::spawn(async move {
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
    });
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
}
