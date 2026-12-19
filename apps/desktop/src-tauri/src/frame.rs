//! Windows keeps the document surface and native controls in a single window.
//! The loopback view can operate only on itself, never on the sync dialog.
use crate::{allowed_navigation, menu, Desktop};
use serde::Deserialize;
use tauri::{
    ipc::CapabilityBuilder,
    window::{Color, Effect, EffectsBuilder},
    AppHandle, Manager, WebviewWindow, WebviewWindowBuilder, Wry,
};

pub fn configure<'a>(
    app: &'a AppHandle,
    window: WebviewWindowBuilder<'a, Wry, AppHandle>,
    origin: &str,
) -> Result<WebviewWindowBuilder<'a, Wry, AppHandle>, String> {
    // Bind to this launch's random port. A remote navigation is separately
    // checked by the WebView and again at the IPC boundary.
    app.add_capability(
        CapabilityBuilder::new("current-modeling-window")
            .window("main")
            .local(false)
            .remote(format!("{origin}/*"))
            .permission("window-controls"),
    )
    .map_err(|_| "无法初始化窗口权限。")?;

    let style = serde_json::to_string(include_str!("frame.css")).unwrap();
    let script = format!("({})({origin:?}, {style})", include_str!("frame.js"));
    Ok(window
        .decorations(false)
        .shadow(false)
        .resizable(true)
        .transparent(true)
        .background_color(Color(0, 0, 0, 0))
        .effects(
            EffectsBuilder::new()
                .effect(Effect::Acrylic)
                .color(Color(235, 240, 248, 95))
                .build(),
        )
        .initialization_script(script))
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub enum Action {
    Minimize,
    ToggleMaximize,
    IsMaximized,
    Close,
    Menu,
}

#[tauri::command]
pub async fn desktop_window(window: WebviewWindow, action: Action) -> Result<bool, String> {
    if window.label() != "main"
        || !allowed_navigation(
            &window.url().map_err(|_| "无法读取窗口地址。")?,
            &window.state::<Desktop>().host.origin,
        )
    {
        return Err("此窗口无操作权限。".into());
    }
    let failed = |_| "窗口操作失败。".to_string();
    match action {
        Action::Minimize => window.minimize().map_err(failed)?,
        Action::ToggleMaximize => {
            if window.is_maximized().map_err(failed)? {
                window.unmaximize().map_err(failed)?;
            } else {
                window.maximize().map_err(failed)?;
            }
        }
        Action::Close => {
            window.close().map_err(failed)?;
            return Ok(false);
        }
        Action::Menu => {
            let popup = menu(window.app_handle()).map_err(failed)?;
            window.popup_menu(&popup).map_err(failed)?;
        }
        Action::IsMaximized => (),
    }
    window.is_maximized().map_err(failed)
}
