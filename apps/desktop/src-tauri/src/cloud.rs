//! Only the bundled, local sync dialog may use this command. Cloud sessions
//! never enter the modeling WebView, its local storage, or the project files.
use crate::{
    host::Response,
    workspace::{credential, forget},
    Desktop,
};
use serde::Deserialize;
use serde_json::json;
use tauri::{AppHandle, Manager, Url, WebviewWindow};
use zeroize::Zeroizing;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Request {
    action: String,
    cloud_url: String,
    #[serde(default)]
    email: String,
    #[serde(default)]
    password: String,
    #[serde(default)]
    code: String,
    #[serde(default)]
    cloud_project_id: String,
    #[serde(default)]
    project_id: String,
}

fn origin(value: &str) -> Result<String, String> {
    let url = Url::parse(value.trim()).map_err(|_| "请填写完整的云端地址。")?;
    let local = matches!(url.host_str(), Some("127.0.0.1" | "[::1]" | "localhost"));
    if !(url.scheme() == "https" || (url.scheme() == "http" && local))
        || url.path() != "/"
        || url.query().is_some()
        || url.fragment().is_some()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.host().is_none()
    {
        return Err("只接受 HTTPS 站点地址。本机调试允许回环 HTTP。".into());
    }
    Ok(url.origin().ascii_serialization())
}

fn project_id(id: &str) -> bool {
    id.starts_with("proj_")
        && id.len() > 5
        && id.len() <= 64
        && id
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-'))
}
pub fn current_project(app: &AppHandle) -> Option<String> {
    let url = app.get_webview_window("main")?.url().ok()?;
    let id = url
        .query_pairs()
        .find(|(k, _)| k == "project_id")?
        .1
        .to_string();
    project_id(&id).then_some(id)
}

fn run(app: &AppHandle, request: Request) -> Result<String, String> {
    let state = app.state::<Desktop>();
    state.workspace.verify()?;
    if request.action == "current" {
        return Ok(current_project(app).unwrap_or_default());
    }
    let url = origin(&request.cloud_url)?;
    let id = &state.workspace.id;
    if request.action == "forget" {
        forget(id, &url)?;
        return Ok("已在此设备上移除云端登录凭据。".into());
    }
    let entry = credential(id, &url)?;
    if request.action == "login" {
        let password = Zeroizing::new(request.password);
        if request.email.trim().is_empty() || password.is_empty() {
            return Err("请填写邮箱和密码。".into());
        }
        #[derive(serde::Serialize)]
        struct Login<'a> {
            command: &'a str,
            cloud_url: &'a str,
            email: &'a str,
            password: &'a str,
            code: &'a str,
        }
        let mut response = state.host.send(
            &Login {
                command: "login",
                cloud_url: &url,
                email: request.email.trim(),
                password: &password,
                code: request.code.trim(),
            },
            90,
        )?;
        if response.status != "ok" {
            return Err(response.message);
        }
        let token = Zeroizing::new(
            response
                .session
                .take()
                .filter(|v| !v.is_empty())
                .ok_or("云端未返回登录凭据。")?,
        );
        entry
            .set_password(&token)
            .map_err(|_| "系统密钥库无法保存登录凭据。")?;
        return Ok("已连接。登录凭据保存在系统密钥库中。".into());
    }
    if !matches!(request.action.as_str(), "pull" | "push")
        || !project_id(&request.project_id)
        || !project_id(&request.cloud_project_id)
    {
        return Err("请检查本地及云端项目 ID。".into());
    }
    if current_project(app).as_deref() != Some(&request.project_id) {
        return Err("当前项目已变化。请打开需要同步的项目，再重新打开同步窗口。".into());
    }
    let token = Zeroizing::new(entry.get_password().map_err(|_| "请先登录此云端。")?);
    let direction = if request.action == "push" {
        "上传到云端"
    } else {
        "从云端下载"
    };
    let confirmation = format!("{}\n本地项目  {}\n云端  {}\n云端项目  {}\n\n同步项目附件及已采用的交付文件。不会删除另一端的资料。",direction,request.project_id,url,request.cloud_project_id);
    if !crate::confirm("确认同步范围", &confirmation) {
        return Ok("已取消。".into());
    }
    #[derive(serde::Serialize)]
    struct Sync<'a> {
        command: &'a str,
        cloud_url: &'a str,
        project_id: &'a str,
        cloud_project_id: &'a str,
        direction: &'a str,
        session: &'a str,
    }
    let Response {
        status, message, ..
    } = state.host.send(
        &Sync {
            command: "sync",
            cloud_url: &url,
            project_id: &request.project_id,
            cloud_project_id: &request.cloud_project_id,
            direction: &request.action,
            session: &token,
        },
        1800,
    )?;
    if status == "ok" {
        Ok(message)
    } else {
        Err(message)
    }
}

pub fn is_dialog(url: &Url) -> bool {
    matches!(
        url.as_str(),
        "tauri://localhost/sync.html"
            | "http://tauri.localhost/sync.html"
            | "https://tauri.localhost/sync.html"
    )
}

#[tauri::command]
pub async fn desktop_sync(window: WebviewWindow, request: Request) -> Result<String, String> {
    let location = window.url().map_err(|_| "此窗口不可用。")?;
    if window.label() != "cloud" || !is_dialog(&location) {
        return Err("此窗口无同步权限。".into());
    }
    let app = window.app_handle().clone();
    tauri::async_runtime::spawn_blocking(move || run(&app, request))
        .await
        .map_err(|_| "操作未完成。".to_string())?
}

pub fn doctor(app: AppHandle) {
    let result = app
        .state::<Desktop>()
        .host
        .send(&json!({"command":"doctor"}), 90);
    let message = match result {
        Ok(r) => r.message,
        Err(e) => e,
    };
    crate::message("本地运行环境", &message);
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn sync_commands_require_the_bundled_dialog() {
        for url in [
            "tauri://localhost/sync.html",
            "http://tauri.localhost/sync.html",
        ] {
            assert!(is_dialog(&Url::parse(url).unwrap()));
        }
        for url in [
            "http://localhost/sync.html",
            "http://tauri.localhost:9000/sync.html",
            "http://tauri.localhost/sync.html?redirect=1",
            "tauri://localhost/index.html",
        ] {
            assert!(!is_dialog(&Url::parse(url).unwrap()));
        }
    }
    #[test]
    fn credentials_bound_to_one_origin() {
        assert_eq!(
            origin("https://EXAMPLE.org:443/").unwrap(),
            "https://example.org"
        );
        assert!(origin("http://127.0.0.1:8000").is_ok());
        for address in [
            "http://example.org",
            "https://auth@example.org",
            "https://example.org/a",
            "https://example.org/?key=a",
            "file:///tmp",
            "http://localhost.example.org",
        ] {
            assert!(origin(address).is_err(), "{address}");
        }
        assert!(project_id("proj_1234"));
        assert!(!project_id("proj_../outside"));
    }
}
