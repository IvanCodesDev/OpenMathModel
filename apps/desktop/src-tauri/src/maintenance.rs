use crate::{confirm, message, Desktop};
use std::{
    fs,
    io::Write,
    path::{Path, PathBuf},
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tauri::{AppHandle, Manager, Url};
use tauri_plugin_updater::UpdaterExt;

pub const URL: Option<&str> = option_env!("OMM_DESKTOP_UPDATE_URL");
pub const KEY: Option<&str> = option_env!("OMM_DESKTOP_UPDATE_PUBKEY");

// The file contains only a fixed incident class, timestamp and build identity.
// Never append exception text, command lines, project paths or session material.
pub fn incident(config: &Path, kind: &'static str) {
    let location = config.join("diagnostics");
    if fs::create_dir_all(&location).is_err() || crate::workspace::real_dir(&location).is_err() {
        return;
    }
    let path = location.join("incidents.jsonl");
    if let Ok(metadata) = fs::symlink_metadata(&path) {
        if !metadata.is_file() || crate::workspace::is_link(&metadata) {
            return;
        }
        if metadata.len() > 128 * 1024 {
            let _ = fs::rename(&path, location.join("previous.jsonl"));
        }
    }
    let timestamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs();
    if let Ok(mut file) = fs::OpenOptions::new().append(true).create(true).open(&path) {
        let data = serde_json::json!({"time":timestamp,"event":kind,
            "version":env!("CARGO_PKG_VERSION"),"platform":std::env::consts::OS});
        let _ = writeln!(file, "{data}");
    }
}

pub fn watch_crashes(config: PathBuf) {
    let location = config.clone();
    std::panic::set_hook(Box::new(move |_| incident(&location, "native_panic")));
    let dirty = config.join("running.lock");
    if dirty.is_file() {
        incident(&config, "previous_exit_unclean");
    }
    let _ = fs::File::create_new(dirty);
}

pub fn open_directory(path: &Path) {
    if crate::workspace::real_dir(path).is_err() {
        message("打开文件夹", "文件夹尚未创建，或包含链接。");
        return;
    }
    #[cfg(windows)]
    let tool =
        PathBuf::from(std::env::var_os("SystemRoot").unwrap_or_default()).join("explorer.exe");
    #[cfg(not(windows))]
    let tool = "/usr/bin/open";
    if std::process::Command::new(tool).arg(path).spawn().is_err() {
        message("打开文件夹", "无法启动系统文件管理器。");
    }
}

pub async fn update(app: AppHandle) {
    let (Some(endpoint), Some(key)) = (URL, KEY) else {
        message(
            "检查更新",
            "当前为本地构建，未连接签名更新源。可使用新版安装包升级，工作区会保留。",
        );
        return;
    };
    let Ok(endpoint) = Url::parse(endpoint) else {
        message("检查更新", "更新地址无效。");
        return;
    };
    if endpoint.scheme() != "https" || key.is_empty() {
        message("检查更新", "缺少安全的更新配置。");
        return;
    }
    let result = async {
        let updater = app
            .updater_builder()
            .pubkey(key)
            .endpoints(vec![endpoint])?
            .timeout(Duration::from_secs(180))
            .build()?;
        let Some(next) = updater.check().await? else {
            message("检查更新", "当前版本已是最新版本。");
            return Ok(());
        };
        if !confirm(
            "安装更新",
            &format!(
                "发现新版本 {}。更新将关闭本地任务窗口，请先保存内容。现在下载并安装吗？",
                next.version
            ),
        ) {
            return Ok(());
        }
        // The updater verifies the configured signature before yielding bytes.
        let bytes = next.download(|_, _| {}, || {}).await?;
        app.state::<Desktop>().host.stop();
        if next.install(bytes).is_err() {
            message("安装失败", "安装未完成，正在重新打开原版本。");
        }
        app.request_restart();
        Ok::<(), tauri_plugin_updater::Error>(())
    }
    .await;
    if result.is_err() {
        message("检查更新", "无法下载或验证更新。当前安装未改动。");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn crash_log_omits_panic_messages_and_recovers_on_reopen() {
        const PROBE: &str = "OMM_TEST_PANIC_DIR";
        if let Some(dir) = std::env::var_os(PROBE) {
            watch_crashes(dir.into());
            panic!("confidential project data");
        }
        let dir = std::env::temp_dir()
            .canonicalize()
            .unwrap()
            .join(crate::workspace::nonce());
        fs::create_dir(&dir).unwrap();
        // Separate processes avoid modifying the test runner's global panic hook.
        for _ in 0..2 {
            let result = std::process::Command::new(std::env::current_exe().unwrap())
                .args([
                    "--exact",
                    "maintenance::tests::crash_log_omits_panic_messages_and_recovers_on_reopen",
                ])
                .env(PROBE, &dir)
                .output()
                .unwrap();
            assert!(!result.status.success());
        }
        let path = dir.join("diagnostics/incidents.jsonl");
        let log = fs::read_to_string(&path).unwrap();
        assert!(!log.contains("confidential"));
        let events: Vec<_> = log
            .lines()
            .map(|line| {
                let entry: serde_json::Value = serde_json::from_str(line).unwrap();
                assert_eq!(entry.as_object().unwrap().len(), 4);
                entry["event"].as_str().unwrap().to_owned()
            })
            .collect();
        assert_eq!(
            events,
            ["native_panic", "previous_exit_unclean", "native_panic"]
        );
        fs::remove_file(path).unwrap();
        fs::remove_file(dir.join("running.lock")).unwrap();
        fs::remove_dir(dir.join("diagnostics")).unwrap();
        fs::remove_dir(dir).unwrap();
    }
}
