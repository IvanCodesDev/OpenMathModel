#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod cloud;
#[cfg(windows)]
mod frame;
mod host;
mod maintenance;
mod workspace;

use host::Host;
use maintenance::{incident, open_directory};
use rfd::{MessageButtons, MessageDialog, MessageDialogResult};
use std::{path::Path, thread, time::Duration};
use tauri::{
    menu::{Menu, MenuBuilder, SubmenuBuilder},
    webview::NewWindowResponse,
    AppHandle, Manager, RunEvent, Url, WebviewUrl, WebviewWindowBuilder, Wry,
};
use workspace::Workspace;

struct Desktop {
    workspace: Workspace,
    host: Host,
}

fn message(title: &str, body: &str) {
    MessageDialog::new()
        .set_title(title)
        .set_description(body)
        .show();
}

fn confirm(title: &str, body: &str) -> bool {
    matches!(
        MessageDialog::new()
            .set_title(title)
            .set_description(body)
            .set_buttons(MessageButtons::OkCancel)
            .show(),
        MessageDialogResult::Ok
    )
}

fn menu(app: &AppHandle<Wry>) -> tauri::Result<Menu<Wry>> {
    let files = SubmenuBuilder::new(app, "工作区")
        .text("workspace", "打开当前工作区")
        .text("switch", "切换工作区…")
        .separator()
        .text("sync", "同步当前项目…")
        .text("synced", "查看已下载资料")
        .separator()
        .quit_with_text("退出 OpenMathModel")
        .build()?;
    let edit = SubmenuBuilder::new(app, "编辑")
        .undo()
        .redo()
        .separator()
        .cut()
        .copy()
        .paste()
        .select_all()
        .build()?;
    let tools = SubmenuBuilder::new(app, "帮助")
        .text("doctor", "检查本地运行环境")
        .text("logs", "查看本机诊断记录")
        .text("update", "检查更新…")
        .text("about", "关于 OpenMathModel")
        .build()?;
    MenuBuilder::new(app)
        .items(&[&files, &edit, &tools])
        .build()
}

fn select_workspace(config: &Path) -> Result<bool, String> {
    let Some(folder) = rfd::FileDialog::new()
        .set_title("选择本地工作区")
        .pick_folder()
    else {
        return Ok(false);
    };
    let path = folder.display();
    let body = format!("OpenMathModel 将在下方文件夹内使用 .openmathmodel 保存本地数据库、项目文件和实验结果。\n\n{path}\n\n只导入你主动选择的文件。切换时应用会重新启动，请先保存当前内容。");
    if !confirm("授权使用此文件夹", &body) {
        return Ok(false);
    }
    Workspace::open(folder)?.save(config)?;
    Ok(true)
}

fn sync_window(app: &AppHandle) {
    if let Some(w) = app.get_webview_window("cloud") {
        let _ = w.set_focus();
        return;
    }
    let builder = WebviewWindowBuilder::new(app, "cloud", WebviewUrl::App("sync.html".into()))
        .title("项目同步 · OpenMathModel")
        .inner_size(490., 710.)
        .min_inner_size(390., 520.)
        .center()
        .prevent_overflow()
        .disable_drag_drop_handler()
        .on_navigation(cloud::is_dialog)
        .on_new_window(|_, _| NewWindowResponse::Deny);
    if builder.build().is_err() {
        message("项目同步", "无法打开同步窗口。");
    }
}

fn action(app: AppHandle, id: String) {
    let Some(state) = app.try_state::<Desktop>() else {
        return;
    };
    let Ok(config) = app.path().app_local_data_dir() else {
        return;
    };
    match id.as_str() {
        "workspace" => open_directory(&state.workspace.root),
        "synced" => open_directory(&state.workspace.dir().join("synced")),
        "switch" => match select_workspace(&config) {
            Ok(true) => app.request_restart(),
            Err(e) => message("切换工作区", &e),
            Ok(false) => (),
        },
        "sync" => sync_window(&app),
        "doctor" => cloud::doctor(app.clone()),
        "logs" => {
            let path = config.join("diagnostics");
            let _ = std::fs::create_dir_all(&path);
            open_directory(&path);
        }
        "update" => {
            tauri::async_runtime::spawn(maintenance::update(app.clone()));
        }
        "about" => {
            let version = &app.package_info().version;
            let root = state.workspace.root.display();
            let body = format!("版本 {version}\n本地建模工作区\n{root}\n\n项目数据保存在本机。同步需要单独确认。异常退出仅在本机记录类型、版本、平台和时间。");
            message("OpenMathModel", &body);
        }
        _ => (),
    }
}

fn allowed_navigation(url: &Url, origin: &str) -> bool {
    url.scheme() == "http"
        && url.host_str() == Some("127.0.0.1")
        && url.origin().ascii_serialization() == origin
        && url.username().is_empty()
        && url.password().is_none()
}

fn launch(app: &AppHandle, config: &Path) -> Result<(), String> {
    let workspace = Workspace::load(config)?;
    let resources = app.path().resource_dir().map_err(|_| "找不到安装目录。")?;
    let (host, url) = Host::start(&resources, &workspace)?;
    let origin = host.origin.clone();
    app.manage(Desktop { workspace, host });
    // The modeling page gets window controls only. Files still arrive through
    // explicit HTML file inputs or drag/drop, never through an fs bridge.
    let window = WebviewWindowBuilder::new(app, "main", WebviewUrl::External(url))
        .title("OpenMathModel")
        .inner_size(1440., 900.)
        .min_inner_size(950., 640.)
        .center()
        .prevent_overflow()
        .incognito(true)
        .disable_drag_drop_handler()
        .on_navigation({
            let origin = origin.clone();
            move |url| allowed_navigation(url, &origin)
        })
        .on_new_window(|_, _| NewWindowResponse::Deny);
    #[cfg(windows)]
    let window = frame::configure(app, window, &origin)?;
    let window = window
        .build()
        .map_err(|_| "无法创建建模窗口。请检查系统 WebView 运行环境。")?;
    if let Some(startup) = app.get_webview_window("launch") {
        let _ = startup.close();
    }
    let _ = window.set_focus();
    let monitor = app.clone();
    let config = config.to_owned();
    thread::spawn(move || loop {
        thread::sleep(Duration::from_secs(2));
        if monitor.get_webview_window("main").is_none() {
            break;
        }
        if monitor.state::<Desktop>().host.unexpected_exit() {
            incident(&config, "host_exit");
            if confirm(
                "本地工作进程已退出",
                "是否重新打开工作区？已保存的项目会保留。",
            ) {
                monitor.request_restart();
            } else {
                monitor.exit(1);
            }
            break;
        }
    });
    Ok(())
}

fn setup(app: &mut tauri::App<Wry>) -> Result<(), Box<dyn std::error::Error>> {
    let config = app.path().app_local_data_dir()?;
    std::fs::create_dir_all(&config)?;
    workspace::real_dir(&config)?;
    maintenance::watch_crashes(config.clone());
    WebviewWindowBuilder::new(app, "launch", WebviewUrl::App("index.html".into()))
        .decorations(!cfg!(windows))
        .title("OpenMathModel")
        .inner_size(440., 180.)
        .center()
        .resizable(false)
        .build()?;
    let handle = app.handle().clone();
    thread::spawn(move || {
        if let Err(e) = launch(&handle, &config) {
            incident(&config, "startup_error");
            if confirm("工作区无法启动", &format!("{e}\n\n现在选择其他工作区吗？"))
            {
                match select_workspace(&config) {
                    Ok(true) => {
                        handle.request_restart();
                        return;
                    }
                    Err(e) => message("工作区", &e),
                    _ => (),
                }
            }
            handle.exit(1);
        }
    });
    Ok(())
}

fn main() {
    let mut builder =
        tauri::Builder::default().plugin(tauri_plugin_single_instance::init(|app, _, _| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.unminimize();
                let _ = window.set_focus();
            }
        }));
    if let Some(key) = maintenance::KEY {
        builder = builder.plugin(tauri_plugin_updater::Builder::new().pubkey(key).build());
    }
    #[cfg(not(windows))]
    let builder = builder
        .menu(menu)
        .invoke_handler(tauri::generate_handler![cloud::desktop_sync]);
    #[cfg(windows)]
    let builder = builder.invoke_handler(tauri::generate_handler![
        cloud::desktop_sync,
        frame::desktop_window
    ]);
    let application = builder
        .on_menu_event(|app, event| {
            let handle = app.clone();
            let id = event.id().as_ref().to_string();
            thread::spawn(move || action(handle, id));
        })
        .setup(setup)
        .on_window_event(|w, event| {
            if w.label() == "main" && matches!(event, tauri::WindowEvent::Destroyed) {
                w.app_handle().exit(0);
            }
        })
        .build(tauri::generate_context!());
    match application {
        Ok(app) => app.run(|handle, event| {
            if matches!(event, RunEvent::Exit) {
                if let Some(state) = handle.try_state::<Desktop>() {
                    state.host.stop();
                }
                if let Ok(dir) = handle.path().app_local_data_dir() {
                    let _ = std::fs::remove_file(dir.join("running.lock"));
                }
            }
        }),
        Err(_) => message(
            "OpenMathModel",
            "桌面运行环境初始化失败，请检查系统 WebView 和应用目录权限。",
        ),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_this_host_can_navigate_the_main_view() {
        let base = "http://127.0.0.1:32123";
        assert!(allowed_navigation(
            &Url::parse(&format!("{base}/workspace/data")).unwrap(),
            base
        ));
        for value in [
            "http://127.0.0.1:1234/",
            "http://localhost:32123/",
            "https://example.org/",
            "file:///tmp/x",
            "http://name@127.0.0.1:32123/",
        ] {
            assert!(!allowed_navigation(&Url::parse(value).unwrap(), base));
        }
    }
}
