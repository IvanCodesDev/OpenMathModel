//! The host only accepts control messages on inherited pipes. Never start an
//! interpreter selected by PATH, a project file, or an IPC caller.
use crate::workspace::{nonce, Workspace};
use serde::{Deserialize, Serialize};
use std::{
    io::{BufRead, BufReader, Read, Write},
    path::{Path, PathBuf},
    process::{Child, ChildStdin, Command, Stdio},
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver},
        Mutex,
    },
    thread,
    time::{Duration, Instant},
};
use tauri::Url;
use zeroize::Zeroizing;

#[derive(Deserialize)]
pub struct Response {
    pub status: String,
    #[serde(default)]
    port: u16,
    #[serde(default)]
    pub message: String,
    pub session: Option<String>,
}

#[derive(Serialize)]
struct Launch<'a> {
    workspace: PathBuf,
    web: PathBuf,
    secret: &'a str,
    ticket: &'a str,
}

struct Pipe {
    input: ChildStdin,
    output: Receiver<Response>,
}

pub struct Host {
    process: Mutex<Child>,
    channel: Mutex<Pipe>,
    closing: AtomicBool,
    pub origin: String,
    #[cfg(windows)]
    _job: Job,
}

impl Host {
    pub fn start(resources: &Path, ws: &Workspace) -> Result<(Self, Url), String> {
        let secret = ws.key()?;
        let ticket = nonce();
        let web = resources.join("web");
        let runtime = resources.join("runtime");
        let python = runtime.join(if cfg!(windows) {
            "python.exe"
        } else {
            "bin/python3"
        });
        if !python.is_file() || !web.join("index.html").is_file() {
            return Err("安装缺少本地运行时或界面资源，请重新安装。".into());
        }
        let mut command = Command::new(python);
        command
            .args(["-I", "-B", "-X", "utf8", "-m", "omm_api.desktop_host"])
            .current_dir(&runtime)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .env_clear()
            .env("OMM_DESKTOP_SIDECAR", "1");
        for key in [
            "SYSTEMROOT",
            "WINDIR",
            "SYSTEMDRIVE",
            "TEMP",
            "TMP",
            "TMPDIR",
            "PATH",
            "PATHEXT",
            "HOME",
            "HOMEDRIVE",
            "HOMEPATH",
            "USERPROFILE",
            "LOCALAPPDATA",
            "APPDATA",
            "PROGRAMDATA",
            "PROGRAMFILES",
            "PROGRAMFILES(X86)",
            "COMSPEC",
            "LANG",
            "LC_ALL",
            "NUMBER_OF_PROCESSORS",
            "PROCESSOR_ARCHITECTURE",
            "OMM_REVIEW_PATCH_SHA256",
            "USERNAME",
            "USER",
        ] {
            if let Some(value) = std::env::var_os(key) {
                command.env(key, value);
            }
        }
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x08000000); // CREATE_NO_WINDOW
        }
        let mut child = command
            .spawn()
            .map_err(|_| "无法启动随应用安装的 Python。")?;
        #[cfg(windows)]
        let job = Job::bind(&child).map_err(|_| {
            let _ = child.kill();
            let _ = child.wait();
            "本地进程保护初始化失败。"
        })?;
        let input = child.stdin.take().unwrap();
        let stream = child.stdout.take().unwrap();
        let (sender, output) = mpsc::sync_channel(1);
        thread::spawn(move || {
            let mut stream = BufReader::new(stream);
            loop {
                let mut line = Zeroizing::new(Vec::new());
                match (&mut stream).take(65537).read_until(b'\n', &mut line) {
                    Ok(1..=65536) if line.last() == Some(&b'\n') => (),
                    _ => break,
                }
                let Ok(reply) = serde_json::from_slice::<Response>(&line) else {
                    break;
                };
                if sender.send(reply).is_err() {
                    break;
                }
            }
        });
        let mut host = Self {
            process: Mutex::new(child),
            channel: Mutex::new(Pipe { input, output }),
            closing: AtomicBool::new(false),
            origin: String::new(),
            #[cfg(windows)]
            _job: job,
        };
        let ready = host.send(
            &Launch {
                workspace: ws.dir(),
                web,
                secret: &secret,
                ticket: &ticket,
            },
            90,
        )?;
        if ready.status != "ready" || ready.port == 0 {
            return Err(if ready.message.is_empty() {
                "启动本地服务失败。".into()
            } else {
                ready.message
            });
        }
        host.origin = format!("http://127.0.0.1:{}", ready.port);
        let url = Url::parse(&format!("{}/_desktop/launch/{}", host.origin, ticket)).unwrap();
        Ok((host, url))
    }

    pub fn send(&self, request: &impl Serialize, seconds: u64) -> Result<Response, String> {
        let mut pipe = self
            .channel
            .try_lock()
            .map_err(|_| "本地服务正在处理其他操作，请稍后重试。")?;
        if self.closing.load(Ordering::Acquire) {
            return Err("本地服务已关闭。".into());
        }
        let line = Zeroizing::new(serde_json::to_vec(request).map_err(|_| "操作参数错误。")?);
        let input = &mut pipe.input;
        input
            .write_all(&line)
            .and_then(|_| input.write_all(b"\n"))
            .and_then(|_| input.flush())
            .map_err(|_| "无法连接本地服务。")?;
        // Never consume a late response as the next request's reply.
        match pipe.output.recv_timeout(Duration::from_secs(seconds)) {
            Ok(response) => Ok(response),
            Err(_) => {
                // Let the window monitor report this as an unexpected exit.
                let _ = self.process.lock().unwrap().kill();
                Err("本地服务无响应或已退出，请重新打开应用。".into())
            }
        }
    }

    pub fn unexpected_exit(&self) -> bool {
        let ended = matches!(self.process.lock().unwrap().try_wait(), Ok(Some(_)));
        ended && !self.closing.load(Ordering::Acquire)
    }

    pub fn stop(&self) {
        self.closing.store(true, Ordering::Release);
        if let Ok(mut pipe) = self.channel.try_lock() {
            let _ = pipe.input.write_all(b"shutdown\n");
            let _ = pipe.input.flush();
        }
        if let Ok(mut child) = self.process.lock() {
            let start = Instant::now();
            while start.elapsed() < Duration::from_secs(6) {
                if let Ok(Some(_)) = child.try_wait() {
                    return;
                }
                thread::sleep(Duration::from_millis(75));
            }
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

impl Drop for Host {
    fn drop(&mut self) {
        self.stop();
    }
}

// Nested sandbox jobs enforce per-experiment limits. This separate parent job
// terminates descendants even if WebView2 or the desktop process crashes.
#[cfg(windows)]
struct Job(isize);
#[cfg(windows)]
impl Job {
    fn bind(child: &Child) -> std::io::Result<Self> {
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::System::JobObjects::*;
        unsafe {
            let handle = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if handle.is_null() {
                return Err(std::io::Error::last_os_error());
            }
            let job = Self(handle as isize);
            let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            if SetInformationJobObject(
                handle,
                JobObjectExtendedLimitInformation,
                (&info as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                std::mem::size_of_val(&info) as u32,
            ) == 0
                || AssignProcessToJobObject(handle, child.as_raw_handle()) == 0
            {
                return Err(std::io::Error::last_os_error());
            }
            Ok(job)
        }
    }
}
#[cfg(windows)]
impl Drop for Job {
    fn drop(&mut self) {
        unsafe {
            windows_sys::Win32::Foundation::CloseHandle(self.0 as _);
        }
    }
}

#[cfg(all(test, windows))]
mod tests {
    use super::*;

    #[test]
    fn losing_parent_job_terminates_its_child() {
        // Start only our own test process. A closed job handle must reap it even
        // when the normal shutdown message cannot be sent.
        const FLAG: &str = "OMM_TEST_WAIT_FOR_PARENT";
        if let Some(ready) = std::env::var_os(FLAG) {
            std::fs::write(ready, "ready").unwrap();
            thread::sleep(Duration::from_secs(12));
            std::process::exit(37);
        }
        let ready = std::env::temp_dir().join(nonce());
        let mut child = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "host::tests::losing_parent_job_terminates_its_child",
            ])
            .env(FLAG, &ready)
            .stdout(Stdio::null())
            .spawn()
            .unwrap();
        let job = Job::bind(&child).unwrap();
        let boot = Instant::now();
        while !ready.is_file() && boot.elapsed() < Duration::from_secs(8) {
            thread::sleep(Duration::from_millis(50));
        }
        std::fs::remove_file(ready).unwrap();
        assert!(child.try_wait().unwrap().is_none());
        let started = Instant::now();
        drop(job);
        // A closed Job can give a zero exit code. The child must not reach
        // its own exit path, even though it was already running.
        assert_ne!(child.wait().unwrap().code(), Some(37));
        assert!(started.elapsed() < Duration::from_secs(8));
    }
}
