//! Launch at login (autostart) across Windows, macOS and Linux.
//!
//! Launches the app with `--minimized` so login start-up quietly sits in the
//! menu bar / system tray instead of popping open the full dashboard window.
//! Uses only the Rust standard library and standard OS mechanisms.

use std::env;
use std::path::Path;
#[cfg(not(target_os = "windows"))]
use std::path::PathBuf;

pub const MINIMIZED_FLAG: &str = "--minimized";
#[cfg(any(not(target_os = "windows"), test))]
const APP_ID: &str = "io.github.yiozolm.watchmadar";
#[cfg(any(target_os = "windows", not(target_os = "macos"), test))]
const APP_NAME: &str = "Madar Monitor";

pub fn should_start_minimized() -> bool {
    args_request_minimized(env::args())
}

fn args_request_minimized<I, S>(args: I) -> bool
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    args.into_iter().any(|arg| arg.as_ref() == MINIMIZED_FLAG)
}

pub fn is_enabled() -> bool {
    let Ok(exe) = env::current_exe() else {
        return false;
    };
    platform_is_enabled(&exe)
}

pub fn set_enabled(enable: bool) -> Result<(), String> {
    let exe = env::current_exe().map_err(|err| format!("cannot resolve executable path: {err}"))?;
    platform_set_enabled(&exe, enable)
}

#[cfg(target_os = "windows")]
const WIN_RUN_KEY: &str = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run";
#[cfg(target_os = "windows")]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[cfg(target_os = "windows")]
fn windows_run_command(exe: &Path) -> String {
    format!("\"{}\" {MINIMIZED_FLAG}", exe.display())
}

#[cfg(target_os = "windows")]
fn platform_is_enabled(exe: &Path) -> bool {
    use std::os::windows::process::CommandExt;
    use std::process::Command;

    let Ok(output) = Command::new("reg.exe")
        .args(["query", WIN_RUN_KEY, "/v", APP_NAME])
        .creation_flags(CREATE_NO_WINDOW)
        .output()
    else {
        return false;
    };
    if !output.status.success() {
        return false;
    }
    let text = String::from_utf8_lossy(&output.stdout);
    let expected = exe.to_string_lossy().to_ascii_lowercase();
    text.to_ascii_lowercase().contains(&expected)
}

#[cfg(target_os = "windows")]
fn platform_set_enabled(exe: &Path, enable: bool) -> Result<(), String> {
    use std::os::windows::process::CommandExt;
    use std::process::Command;

    let status = if enable {
        let value = windows_run_command(exe);
        Command::new("reg.exe")
            .args(["add", WIN_RUN_KEY, "/v", APP_NAME, "/t", "REG_SZ", "/d", &value, "/f"])
            .creation_flags(CREATE_NO_WINDOW)
            .status()
    } else {
        Command::new("reg.exe")
            .args(["delete", WIN_RUN_KEY, "/v", APP_NAME, "/f"])
            .creation_flags(CREATE_NO_WINDOW)
            .status()
    };
    match status {
        Ok(st) if st.success() || !enable => Ok(()),
        Ok(st) => Err(format!("reg.exe exited with {st}")),
        Err(err) => Err(format!("failed to invoke reg.exe: {err}")),
    }
}

#[cfg(target_os = "macos")]
fn macos_plist_path() -> Option<PathBuf> {
    let home = env::var_os("HOME")?;
    Some(
        PathBuf::from(home)
            .join("Library")
            .join("LaunchAgents")
            .join(format!("{APP_ID}.plist")),
    )
}

#[cfg(any(target_os = "macos", test))]
fn xml_escape(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for ch in input.chars() {
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&apos;"),
            _ => out.push(ch),
        }
    }
    out
}

#[cfg(any(target_os = "macos", test))]
fn build_macos_plist(exe: &Path) -> String {
    let escaped = xml_escape(&exe.to_string_lossy());
    format!(
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n\
<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n\
<plist version=\"1.0\">\n\
<dict>\n\
  <key>Label</key>\n\
  <string>{APP_ID}</string>\n\
  <key>ProgramArguments</key>\n\
  <array>\n\
    <string>{escaped}</string>\n\
    <string>{MINIMIZED_FLAG}</string>\n\
  </array>\n\
  <key>RunAtLoad</key>\n\
  <true/>\n\
</dict>\n\
</plist>\n"
    )
}

#[cfg(target_os = "macos")]
fn platform_is_enabled(_exe: &Path) -> bool {
    macos_plist_path().is_some_and(|path| path.is_file())
}

#[cfg(target_os = "macos")]
fn platform_set_enabled(exe: &Path, enable: bool) -> Result<(), String> {
    use std::fs;

    let path = macos_plist_path().ok_or_else(|| "HOME is not set".to_string())?;
    if enable {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent).map_err(|err| err.to_string())?;
        }
        fs::write(&path, build_macos_plist(exe)).map_err(|err| err.to_string())
    } else {
        if path.exists() {
            fs::remove_file(&path).map_err(|err| err.to_string())?;
        }
        Ok(())
    }
}

#[cfg(all(not(target_os = "windows"), not(target_os = "macos")))]
fn linux_desktop_path() -> Option<PathBuf> {
    let base = env::var_os("XDG_CONFIG_HOME")
        .map(PathBuf::from)
        .or_else(|| env::var_os("HOME").map(|h| PathBuf::from(h).join(".config")))?;
    Some(base.join("autostart").join(format!("{APP_ID}.desktop")))
}

#[cfg(any(all(not(target_os = "windows"), not(target_os = "macos")), test))]
fn build_linux_desktop_entry(exe: &Path) -> String {
    let quoted_exe = exe.to_string_lossy().replace('\\', "\\\\").replace('"', "\\\"");
    format!(
        "[Desktop Entry]\n\
Type=Application\n\
Version=1.0\n\
Name={APP_NAME}\n\
Comment=Madar HPC Resource Monitor\n\
Exec=\"{quoted_exe}\" {MINIMIZED_FLAG}\n\
Terminal=false\n\
StartupNotify=false\n\
X-GNOME-Autostart-enabled=true\n"
    )
}

#[cfg(all(not(target_os = "windows"), not(target_os = "macos")))]
fn platform_is_enabled(_exe: &Path) -> bool {
    linux_desktop_path().is_some_and(|path| path.is_file())
}

#[cfg(all(not(target_os = "windows"), not(target_os = "macos")))]
fn platform_set_enabled(exe: &Path, enable: bool) -> Result<(), String> {
    use std::fs;

    let path = linux_desktop_path().ok_or_else(|| "HOME / XDG_CONFIG_HOME is not set".to_string())?;
    if enable {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent).map_err(|err| err.to_string())?;
        }
        fs::write(&path, build_linux_desktop_entry(exe)).map_err(|err| err.to_string())
    } else {
        if path.exists() {
            fs::remove_file(&path).map_err(|err| err.to_string())?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn detects_minimized_cli_flag() {
        assert!(args_request_minimized(["watchmadar-desktop", "--minimized"]));
        assert!(!args_request_minimized(["watchmadar-desktop"]));
    }

    #[test]
    fn formats_macos_plist_and_escapes_xml() {
        let plist = build_macos_plist(Path::new("/Applications/Madar & Monitor.app/Contents/MacOS/app"));
        assert!(plist.contains("Madar &amp; Monitor.app"));
        assert!(plist.contains("<string>--minimized</string>"));
        assert!(plist.contains("<true/>"));
    }

    #[test]
    fn formats_linux_autostart_desktop_entry() {
        let entry = build_linux_desktop_entry(Path::new("/opt/Madar Monitor/watchmadar-desktop"));
        assert!(entry.contains("Exec=\"/opt/Madar Monitor/watchmadar-desktop\" --minimized"));
        assert!(entry.contains("X-GNOME-Autostart-enabled=true"));
    }
}
