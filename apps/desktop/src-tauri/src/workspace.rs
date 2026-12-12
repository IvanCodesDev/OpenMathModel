use keyring::{Entry, Error};
use rand::{rngs::OsRng, RngCore};
use sha2::{Digest, Sha256};
use std::{
    fs, io,
    path::{Path, PathBuf},
};
use zeroize::Zeroizing;

const SERVICE: &str = "com.ivancodesdev.openmathmodel";
const MARKER: &str = "desktop-workspace.id";

pub fn nonce() -> String {
    let mut bytes = [0; 32];
    OsRng.fill_bytes(&mut bytes);
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

pub fn is_link(meta: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return true;
        }
    }
    meta.file_type().is_symlink()
}

// Fail closed on a replaced directory. Never create a workspace inside a symlink.
pub fn real_dir(path: &Path) -> io::Result<()> {
    if !path.is_absolute()
        || path
            .components()
            .any(|p| matches!(p, std::path::Component::ParentDir))
    {
        return Err(io::Error::other("invalid workspace path"));
    }
    for parent in path.ancestors() {
        let meta = fs::symlink_metadata(parent)?;
        if !meta.is_dir() || is_link(&meta) {
            return Err(io::Error::other("workspace path redirected"));
        }
    }
    Ok(())
}

fn checked_file(path: &Path) -> io::Result<Option<String>> {
    match fs::symlink_metadata(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Ok(meta) if meta.is_file() && !is_link(&meta) && meta.len() < 32768 => {
            fs::read_to_string(path).map(Some)
        }
        _ => Err(io::Error::other("invalid workspace metadata")),
    }
}

#[derive(Clone, serde::Serialize, serde::Deserialize)]
pub struct Workspace {
    pub root: PathBuf,
    pub id: String,
}

impl Workspace {
    pub fn dir(&self) -> PathBuf {
        self.root.join(".openmathmodel")
    }

    pub fn key(&self) -> Result<Zeroizing<String>, String> {
        self.verify()?;
        let key = credential(&self.id, "local")?
            .get_password()
            .map_err(|_| "无法读取工作区密钥。请使用原系统账户解锁密钥库。")?;
        if !valid_id(&key) {
            return Err("工作区密钥损坏，已停止打开。".into());
        }
        Ok(Zeroizing::new(key))
    }

    pub fn verify(&self) -> Result<(), String> {
        let dir = self.dir();
        real_dir(&dir).map_err(|_| "工作区不存在或路径发生变化。")?;
        let marker = checked_file(&dir.join(MARKER)).map_err(|_| "工作区标记不可读。")?;
        if !valid_id(&self.id) || marker.as_deref() != Some(&self.id) {
            return Err("工作区标记不匹配，已停止打开。".into());
        }
        Ok(())
    }

    pub fn open(root: PathBuf) -> Result<Self, String> {
        real_dir(&root).map_err(|_| "请选择本机真实目录，不能使用链接或重定向路径。")?;
        let dir = root.join(".openmathmodel");
        let marker = dir.join(MARKER);
        let id = match fs::create_dir(&dir) {
            Ok(()) => Self::initialize(&marker).inspect_err(|_| {
                // A locked keychain should not leave the default workspace unusable.
                // Remove only the new directory, and only if it is still empty.
                let _ = fs::remove_dir(&dir);
            })?,
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {
                real_dir(&dir).map_err(|_| "工作区目录被替换或重定向。")?;
                checked_file(&marker)
                    .ok()
                    .flatten()
                    .ok_or("目录中有未识别的 .openmathmodel，请另选工作区。")?
            }
            Err(_) => return Err("所选目录不可写。".into()),
        };
        let workspace = Self { root, id };
        workspace.key()?;
        Ok(workspace)
    }

    fn initialize(marker: &Path) -> Result<String, String> {
        let id = nonce();
        let entry = credential(&id, "local")?;
        let password = Zeroizing::new(nonce());
        entry
            .set_password(&password)
            .map_err(|_| "无法将本地密钥写入系统密钥库。")?;
        if let Err(e) = write_new(marker, &id) {
            let _ = entry.delete_credential();
            return Err(format!("无法创建工作区标记 ({})", e.kind()));
        }
        Ok(id)
    }

    pub fn load(config: &Path) -> Result<Self, String> {
        fs::create_dir_all(config).map_err(|_| "无法创建应用目录。")?;
        let path = config.join("workspace.json");
        if let Some(text) = checked_file(&path).map_err(|_| "工作区设置无法读取。")? {
            let workspace: Self = serde_json::from_str(&text).map_err(|_| "工作区设置损坏。")?;
            workspace.verify()?;
            return Ok(workspace);
        }
        let root = config.join("Projects");
        fs::create_dir_all(&root).map_err(|_| "无法创建默认工作区。")?;
        let workspace = Self::open(root)?;
        workspace.save(config)?;
        Ok(workspace)
    }

    pub fn save(&self, config: &Path) -> Result<(), String> {
        self.verify()?;
        let json = serde_json::to_string(self).map_err(|_| "目录无法编码。")?;
        let tmp = config.join(format!("{}.tmp", nonce()));
        write_new(&tmp, &json)
            .and_then(|_| fs::rename(tmp, config.join("workspace.json")))
            .map_err(|_| "无法保存工作区设置。".into())
    }
}

fn write_new(path: &Path, text: &str) -> io::Result<()> {
    use io::Write;
    let mut file = fs::File::create_new(path)?;
    file.write_all(text.as_bytes())?;
    file.sync_all()
}

fn valid_id(id: &str) -> bool {
    id.len() == 64 && id.bytes().all(|byte| byte.is_ascii_hexdigit())
}

pub fn credential(id: &str, origin: &str) -> Result<Entry, String> {
    let account = format!("{}-{:x}", id, Sha256::digest(origin.as_bytes()));
    Entry::new(SERVICE, &account).map_err(|_| "系统密钥库不可用。".into())
}

pub fn forget(id: &str, origin: &str) -> Result<(), String> {
    match credential(id, origin)?.delete_credential() {
        Ok(()) | Err(Error::NoEntry) => Ok(()),
        Err(_) => Err("清除本机登录凭据失败。".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn workspace_identity_cannot_be_swapped() {
        let tmp = std::env::temp_dir();
        #[cfg(not(windows))]
        let tmp = tmp.canonicalize().unwrap();
        let root = tmp.join(nonce());
        let ws = Workspace {
            root: root.clone(),
            id: nonce(),
        };
        fs::create_dir_all(ws.dir()).unwrap();
        assert!(ws.verify().is_err());
        write_new(&ws.dir().join(MARKER), &ws.id).unwrap();
        ws.verify().unwrap();
        fs::write(ws.dir().join(MARKER), nonce()).unwrap();
        assert!(ws.verify().is_err());
        assert!(real_dir(&root.join("..")).is_err());
        fs::remove_file(ws.dir().join(MARKER)).unwrap();
        fs::remove_dir(ws.dir()).unwrap();
        fs::remove_dir(root).unwrap();
    }
    #[test]
    #[ignore = "requires an interactive OS keychain"]
    fn system_keychain_roundtrip() {
        let id = nonce();
        let entry = credential(&id, "qa").unwrap();
        let secret = nonce();
        entry.set_password(&secret).unwrap();
        let read = entry.get_password().unwrap();
        forget(&id, "qa").unwrap();
        assert_eq!(read, secret);
        assert!(matches!(entry.get_password(), Err(Error::NoEntry)));
    }
}
