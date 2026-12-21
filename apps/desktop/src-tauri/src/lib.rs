//! Madar HPC Monitor desktop app.
//!
//! A thin native shell around the Python core. It starts `watchmadar-core`
//! (bundled as a Tauri sidecar), points its window at the core's local web
//! UI, and adds what a browser tab cannot: a menu-bar / tray icon showing the
//! number of idle GPUs, one instance per user, and staying alive with the
//! window closed. All cluster logic stays in the core, so the browser version
//! and this app always show the same data.

mod autostart;
mod notify;
mod sidecar;
mod status;

use std::sync::atomic::{AtomicBool, Ordering};

use tauri::{
    menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    webview::PageLoadEvent,
    AppHandle, Manager, RunEvent, WindowEvent,
};
use tauri_plugin_opener::OpenerExt;

pub(crate) const MAIN_WINDOW: &str = "main";
pub(crate) const TRAY_ID: &str = "main";
const RELEASES_URL: &str = "https://github.com/Yiozolm/WatchMadar/releases";

/// Without a tray icon (e.g. a Linux desktop with no status area) a hidden
/// window could not be brought back, so closing it quits the app instead.
static TRAY_AVAILABLE: AtomicBool = AtomicBool::new(false);

pub fn run() {
    tauri::Builder::default()
        // Must be the first plugin: a second launch only brings this one forward.
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| show_main_window(app)))
        .plugin(tauri_plugin_shell::init())
        .plugin(tauri_plugin_opener::init())
        .manage(sidecar::CoreState::default())
        .setup(|app| {
            match build_tray(app.handle()) {
                Ok(()) => TRAY_AVAILABLE.store(true, Ordering::SeqCst),
                Err(err) => eprintln!("[madar-desktop] no tray icon, closing the window will quit: {err}"),
            }
            if autostart::should_start_minimized() && TRAY_AVAILABLE.load(Ordering::SeqCst) {
                if let Some(window) = app.get_webview_window(MAIN_WINDOW) {
                    let _ = window.hide();
                }
            }
            sidecar::start(app.handle().clone());
            status::start(app.handle().clone());
            Ok(())
        })
        .on_page_load(|webview, payload| {
            // The start-up page may finish loading after the core already failed.
            if payload.event() == PageLoadEvent::Finished && webview.label() == MAIN_WINDOW {
                sidecar::replay_error(webview);
            }
        })
        .on_window_event(|window, event| {
            // Closing the window keeps the app, and the menu-bar icon, running.
            if let WindowEvent::CloseRequested { api, .. } = event {
                if window.label() == MAIN_WINDOW && TRAY_AVAILABLE.load(Ordering::SeqCst) {
                    api.prevent_close();
                    let _ = window.hide();
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building the Madar Monitor app")
        .run(|app, event| match event {
            RunEvent::Exit => sidecar::stop(app),
            #[cfg(target_os = "macos")]
            RunEvent::Reopen { .. } => show_main_window(app),
            _ => {}
        });
}

pub(crate) fn show_main_window(app: &AppHandle) {
    if let Some(window) = app.get_webview_window(MAIN_WINDOW) {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn build_tray(app: &AppHandle) -> tauri::Result<()> {
    let open = MenuItem::with_id(app, "open", "打开监控面板 (Open Dashboard)", true, None::<&str>)?;
    let browser = MenuItem::with_id(app, "browser", "在浏览器中打开 (Open in Browser)", true, None::<&str>)?;
    let refresh = MenuItem::with_id(app, "refresh", "立即刷新数据 (Refresh Now)", true, None::<&str>)?;
    let folder = MenuItem::with_id(app, "folder", "打开配置目录 (Settings Folder)", true, None::<&str>)?;
    let autostart_item = CheckMenuItem::with_id(
        app,
        "autostart",
        "开机静默自启 (Launch at Login)",
        true,
        autostart::is_enabled(),
        None::<&str>,
    )?;
    let releases = MenuItem::with_id(app, "releases", "查看版本更新 (GitHub Releases)", true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", "退出 (Quit)", true, None::<&str>)?;
    let sep_top = PredefinedMenuItem::separator(app)?;
    let separator = PredefinedMenuItem::separator(app)?;
    let menu = Menu::with_items(
        app,
        &[&open, &browser, &refresh, &folder, &sep_top, &autostart_item, &releases, &separator, &quit],
    )?;
    let autostart_for_menu = autostart_item.clone();

    let builder = TrayIconBuilder::with_id(TRAY_ID)
        .icon(tray_icon()?)
        .tooltip("Madar HPC Monitor")
        .menu(&menu)
        // macOS: a click opens the menu, as for every menu-bar item.
        // Windows / Linux: left click opens the dashboard, right click the menu.
        .show_menu_on_left_click(cfg!(target_os = "macos"))
        .on_menu_event(move |app, event| match event.id.as_ref() {
            "open" => show_main_window(app),
            "browser" => open_in_browser(app),
            "refresh" => refresh_now(app),
            "folder" => open_settings_folder(app),
            "autostart" => {
                let target = autostart_for_menu
                    .is_checked()
                    .unwrap_or_else(|_| !autostart::is_enabled());
                if let Err(err) = autostart::set_enabled(target) {
                    eprintln!("[madar-desktop] failed to toggle autostart: {err}");
                    let _ = autostart_for_menu.set_checked(autostart::is_enabled());
                }
            }
            "releases" => {
                let _ = app.opener().open_url(RELEASES_URL, None::<&str>);
            }
            "quit" => app.exit(0),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                if !cfg!(target_os = "macos") {
                    show_main_window(tray.app_handle());
                }
            }
        });
    // A template image is drawn by macOS in the menu bar's own colour (light/dark).
    #[cfg(target_os = "macos")]
    let builder = builder.icon_as_template(true);
    builder.build(app)?;
    Ok(())
}

fn tray_icon() -> tauri::Result<tauri::image::Image<'static>> {
    #[cfg(target_os = "macos")]
    let bytes: &[u8] = include_bytes!("../icons/tray-template.png");
    #[cfg(not(target_os = "macos"))]
    let bytes: &[u8] = include_bytes!("../icons/tray.png");
    tauri::image::Image::from_bytes(bytes)
}

fn open_in_browser(app: &AppHandle) {
    if let Some(ready) = sidecar::ready(app) {
        let _ = app.opener().open_url(ready.url, None::<&str>);
    }
}

fn open_settings_folder(app: &AppHandle) {
    if let Some(folder) = sidecar::ready(app).and_then(|ready| ready.settings_folder()) {
        let _ = app.opener().open_path(folder, None::<&str>);
    }
}

fn refresh_now(app: &AppHandle) {
    // Let the page refresh itself (it shows a toast) when it is on screen…
    if let Some(window) = app.get_webview_window(MAIN_WINDOW) {
        if sidecar::ready(app).is_some() && window.is_visible().unwrap_or(false) {
            let _ = window.eval("typeof fetchMetrics === 'function' && fetchMetrics(true, true)");
        }
    }
    // …and always refresh the menu-bar numbers.
    status::poke(true);
}
