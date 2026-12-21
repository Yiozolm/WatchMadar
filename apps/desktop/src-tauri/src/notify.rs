//! Lightweight native OS desktop notifications with zero extra dependencies.
//!
//! Runs even when the dashboard window is hidden in the menu bar / system tray,
//! and works for both installed bundles and Windows single-file portable builds.

use std::process::{Command, Stdio};

#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[cfg(target_os = "windows")]
const WIN_TOAST_PS: &str = "\
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; \
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; \
$xml = [Windows.Data.Xml.Dom.XmlDocument]::new(); \
$xml.LoadXml('<toast><visual><binding template=\"ToastGeneric\"><text id=\"1\"></text><text id=\"2\"></text></binding></visual></toast>'); \
$texts = $xml.GetElementsByTagName('text'); \
$texts.Item(0).AppendChild($xml.CreateTextNode($env:WM_NOTIFY_TITLE)) > $null; \
$texts.Item(1).AppendChild($xml.CreateTextNode($env:WM_NOTIFY_BODY)) > $null; \
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); \
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show($toast)";

pub fn sanitize_field(text: &str, max_chars: usize) -> String {
    let single_line: String = text
        .chars()
        .map(|ch| if ch == '\r' || ch == '\n' { ' ' } else { ch })
        .collect();
    let trimmed = single_line.trim();
    if trimmed.chars().count() <= max_chars {
        return trimmed.to_string();
    }
    let mut out: String = trimmed.chars().take(max_chars).collect();
    out.push('…');
    out
}

pub fn send(title: &str, body: &str) {
    let clean_title = sanitize_field(title, 120);
    let clean_body = sanitize_field(body, 240);
    if clean_title.is_empty() && clean_body.is_empty() {
        return;
    }
    dispatch_os_notification(&clean_title, &clean_body);
}

#[cfg(target_os = "windows")]
fn dispatch_os_notification(title: &str, body: &str) {
    use std::os::windows::process::CommandExt;

    let _ = Command::new("powershell.exe")
        .args(["-NoProfile", "-NonInteractive", "-Command", WIN_TOAST_PS])
        .env("WM_NOTIFY_TITLE", title)
        .env("WM_NOTIFY_BODY", body)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .creation_flags(CREATE_NO_WINDOW)
        .spawn();
}

#[cfg(target_os = "macos")]
fn dispatch_os_notification(title: &str, body: &str) {
    let _ = Command::new("/usr/bin/osascript")
        .args([
            "-e",
            "on run argv",
            "-e",
            "display notification (item 2 of argv) with title (item 1 of argv)",
            "-e",
            "end run",
            "--",
            title,
            body,
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
}

#[cfg(all(not(target_os = "windows"), not(target_os = "macos")))]
fn dispatch_os_notification(title: &str, body: &str) {
    let _ = Command::new("notify-send")
        .args(["-a", "Madar Monitor", title, body])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sanitizes_newlines_and_caps_character_length() {
        assert_eq!(sanitize_field("line 1\nline 2\r\n", 50), "line 1 line 2");
        assert_eq!(sanitize_field("任务内存溢出告警", 4), "任务内存…");
    }
}
