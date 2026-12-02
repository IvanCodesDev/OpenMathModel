import { existsSync } from "node:fs";
import { spawn } from "node:child_process";
import { createConnection } from "node:net";
import { fileURLToPath } from "node:url";
import { dirname, join, resolve } from "node:path";

const repositoryRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const apiOrigin = process.env.OMM_API_PROXY_TARGET ?? "http://127.0.0.1:8000";
let proxyTarget = apiOrigin;
let apiUrl;
let healthUrl;
const children = new Set();
let stopping = false;
let stopPromise;
let requestedExitCode = 0;
let resolveLifecycle;
const lifecycle = new Promise(resolveDone => {
  resolveLifecycle = resolveDone;
});

function pythonExecutable() {
  const candidates = process.platform === "win32"
    ? [
        join(repositoryRoot, ".venv", "Scripts", "python.exe"),
        join(repositoryRoot, "backend", "api", ".venv", "Scripts", "python.exe"),
      ]
    : [
        join(repositoryRoot, ".venv", "bin", "python"),
        join(repositoryRoot, "backend", "api", ".venv", "bin", "python"),
      ];
  return candidates.find(existsSync);
}

const localPgScript = join(repositoryRoot, "tools", "pg-dev.ps1");
const localPgPort = 5433;

// 仅当数据库目标是 tools/pg-dev.ps1 的本地实例（默认连接串）时才代管；
// 显式覆盖 OMM_DATABASE_URL 到 Docker/远端库的场景不插手。
function usesLocalPg() {
  const url = process.env.OMM_DATABASE_URL;
  if (!url) return true;
  return url.includes(`127.0.0.1:${localPgPort}/`) || url.includes(`localhost:${localPgPort}/`);
}

function pgReachable(timeoutMs) {
  return new Promise(resolveDone => {
    const socket = createConnection({ host: "127.0.0.1", port: localPgPort });
    const finish = ok => {
      socket.destroy();
      resolveDone(ok);
    };
    socket.setTimeout(timeoutMs, () => finish(false));
    socket.once("connect", () => finish(true));
    socket.once("error", () => finish(false));
  });
}

// PG 未运行是本地最常见的启动失败原因（免安装实例不随机器自启）：
// 起 API 前自动拉起，让 `npm run dev` 成为唯一需要记住的启动命令。
// pg_ctl 启动的 postgres 自行驻留，不进 children，Ctrl+C 不随开发进程停库。
async function ensureLocalPostgres() {
  if (process.platform !== "win32" || !existsSync(localPgScript) || !usesLocalPg()) return;
  if (await pgReachable(800)) return;
  console.log(`[dev] 本地 PostgreSQL（127.0.0.1:${localPgPort}）未运行，自动启动…`);
  const exitCode = await new Promise(resolveDone => {
    const child = spawn(
      "powershell",
      ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", localPgScript, "start"],
      { cwd: repositoryRoot, stdio: "inherit", windowsHide: true },
    );
    child.once("exit", code => resolveDone(code ?? 1));
    child.once("error", () => resolveDone(1));
  });
  if (exitCode !== 0 || !(await pgReachable(2_000))) {
    console.warn(
      "[dev] PostgreSQL 自动启动未成功；首次使用请先执行 .\\tools\\pg-dev.ps1 init。API 仍将启动，连库失败时见其报错。",
    );
  }
}

function localApiBinding() {
  if (apiUrl.protocol !== "http:" || apiUrl.username || apiUrl.password) return null;
  if (apiUrl.pathname !== "/" || apiUrl.search || apiUrl.hash) return null;
  const hostname = apiUrl.hostname.replace(/^\[|\]$/g, "");
  if (!["127.0.0.1", "localhost", "::1"].includes(hostname)) return null;
  const port = Number(apiUrl.port || "80");
  if (!Number.isSafeInteger(port) || port < 1 || port > 65_535) return null;
  return { host: hostname === "localhost" ? "127.0.0.1" : hostname, port };
}

async function apiHealthy() {
  try {
    const response = await fetch(healthUrl, { signal: AbortSignal.timeout(900) });
    if (!response.ok) return false;
    const payload = await response.json();
    return payload?.status === "ok";
  } catch {
    return false;
  }
}

async function apiSystem() {
  try {
    const response = await fetch(new URL("/api/system", healthUrl), { signal: AbortSignal.timeout(1_500) });
    if (!response.ok) return null;
    return await response.json();
  } catch {
    return null;
  }
}

function formatLocalTime(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const pad = value => String(value).padStart(2, "0");
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} `
    + `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

// /api/system 的 code 摘要（backend/api/omm_api/code_identity.py）→「（代码 014c49d（+2 处未提交改动），
// 启动于 10-03 12:13:50）」；老版本后端没有这一项时返回空串。
function describeCode(code) {
  if (!code?.available) return "";
  const parts = [];
  if (typeof code.git === "string") {
    parts.push(`代码 ${code.git}${code.dirty ? `（+${code.dirty} 处未提交改动）` : ""}`);
  } else if (typeof code.code === "string") {
    parts.push(`代码指纹 ${code.code}`);
  }
  const started = typeof code.started_at === "string" ? formatLocalTime(code.started_at) : "";
  if (started) parts.push(`启动于 ${started}`);
  return parts.length ? `（${parts.join("，")}）` : "";
}

// 复用的 API 不会因为这次启动而重载，它启动之后改过的后端 / 智能体源码一概没加载。照常复用
// （它可能有在途任务，不替用户停），但要醒目提醒，免得把旧代码的真跑结果算到新代码头上。
async function reportReusedApi(origin) {
  const system = await apiSystem();
  const code = system?.code;
  console.log(`[dev] 复用已运行的 API：${origin}${describeCode(code)}`);
  if (system?.execution_mode === "worker") {
    console.log("[dev] 工作流由原部署的独立 Worker 推进。");
  }
  if (code?.available && code.stale) {
    console.warn(
      `[dev] 注意：这个 API 进程启动之后有 ${code.stale_files} 个后端 / 智能体源文件改过，它不带热重载，`
        + (system?.execution_mode === "worker"
          ? "请从原部署重启 API 和工作流 Worker，再验证新代码。"
          : "请重启原 API，再验证新代码。"),
    );
  }
}

function childExitCode(code, signal) {
  if (typeof code === "number") return code;
  return signal ? 1 : 0;
}

function start(command, args, options = {}, policy = {}) {
  const child = spawn(command, args, {
    cwd: repositoryRoot,
    detached: process.platform !== "win32",
    windowsHide: true,
    env: process.env,
    stdio: "inherit",
    ...options,
  });
  children.add(child);
  child.once("error", error => {
    children.delete(child);
    if (stopping) return;
    console.error(`\n[dev] ${command} 启动失败：${error.message}`);
    void stop(1);
  });
  child.once("exit", (code, signal) => {
    children.delete(child);
    if (stopping) return;
    const rawExitCode = childExitCode(code, signal);
    const exitCode = rawExitCode === 0 && policy.zeroExitIsError ? 1 : rawExitCode;
    if (exitCode !== 0) {
      console.error(`\n[dev] ${command} 异常退出（code=${code ?? "null"}, signal=${signal ?? "none"}）`);
    }
    void stop(exitCode);
  });
  return child;
}

async function waitForApi(apiChild) {
  const deadline = Date.now() + 15_000;
  while (Date.now() < deadline) {
    if (await apiHealthy()) {
      const system = await apiSystem();
      if (typeof system?.dev_worker_autostart === "boolean") return system;
    }
    if (apiChild.exitCode !== null || apiChild.signalCode !== null) {
      throw new Error(`API 进程提前退出（code=${apiChild.exitCode ?? "null"}）`);
    }
    await new Promise(resolveDelay => setTimeout(resolveDelay, 250));
  }
  throw new Error(`API 启动超时，请检查 ${healthUrl} 和 /api/system 的工作流配置。`);
}

function waitForExit(child, timeoutMs) {
  if (child.exitCode !== null || child.signalCode !== null) return Promise.resolve(true);
  return new Promise(resolveDone => {
    const timer = setTimeout(() => {
      child.removeListener("exit", onExit);
      resolveDone(false);
    }, timeoutMs);
    const onExit = () => {
      clearTimeout(timer);
      resolveDone(true);
    };
    child.once("exit", onExit);
  });
}

function processGroupAlive(pid) {
  try {
    process.kill(-pid, 0);
    return true;
  } catch {
    return false;
  }
}

async function waitForGroupExit(pid, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (!processGroupAlive(pid)) return true;
    await new Promise(resolveDelay => setTimeout(resolveDelay, 50));
  }
  return !processGroupAlive(pid);
}

async function runTaskkill(pid) {
  return new Promise(resolveDone => {
    let settled = false;
    const finish = code => {
      if (settled) return;
      settled = true;
      resolveDone(code);
    };
    try {
      const killer = spawn("taskkill", ["/pid", String(pid), "/T", "/F"], {
        stdio: "ignore",
        windowsHide: true,
      });
      killer.once("exit", code => finish(code ?? 1));
      killer.once("error", () => finish(1));
    } catch {
      finish(1);
    }
  });
}

async function terminate(child) {
  if (!child.pid || child.exitCode !== null || child.signalCode !== null) return;
  if (process.platform === "win32") {
    const taskkillCode = await runTaskkill(child.pid);
    if (taskkillCode !== 0 && child.exitCode === null) {
      try { child.kill("SIGTERM"); } catch { /* 后续存活检查统一处理 */ }
    }
    if (!(await waitForExit(child, 2_000)) && child.exitCode === null) {
      try { child.kill("SIGKILL"); } catch { /* 后续存活检查统一处理 */ }
    }
    await waitForExit(child, 1_000);
  } else {
    try {
      process.kill(-child.pid, "SIGTERM");
    } catch {
      try { child.kill("SIGTERM"); } catch { /* 后续存活检查统一处理 */ }
    }
    await waitForExit(child, 2_000);
    if (processGroupAlive(child.pid)) {
      try {
        process.kill(-child.pid, "SIGKILL");
      } catch {
        try { child.kill("SIGKILL"); } catch { /* 后续存活检查统一处理 */ }
      }
      await Promise.all([waitForExit(child, 1_000), waitForGroupExit(child.pid, 1_000)]);
    }
  }
  const stillAlive = process.platform === "win32"
    ? child.exitCode === null && child.signalCode === null
    : processGroupAlive(child.pid);
  if (stillAlive) {
    requestedExitCode = Math.max(requestedExitCode, 1);
    console.error(`[dev] 未确认子进程已停止：PID ${child.pid}`);
  }
}

function stop(exitCode = 0) {
  requestedExitCode = Math.max(requestedExitCode, exitCode);
  if (stopPromise) return stopPromise;
  stopping = true;
  stopPromise = (async () => {
    await Promise.all([...children].map(terminate));
    resolveLifecycle(requestedExitCode);
    return requestedExitCode;
  })();
  return stopPromise;
}

process.once("SIGINT", () => void stop(0));
process.once("SIGTERM", () => void stop(0));
if (process.platform === "win32") process.once("SIGBREAK", () => void stop(0));

async function main() {
  try {
    apiUrl = new URL(apiOrigin);
  } catch {
    throw new Error("OMM_API_PROXY_TARGET 必须是完整的 HTTP(S) URL。");
  }
  if (!["http:", "https:"].includes(apiUrl.protocol)) {
    throw new Error("OMM_API_PROXY_TARGET 仅支持 HTTP(S) URL。");
  }
  if (apiUrl.username || apiUrl.password) {
    throw new Error("OMM_API_PROXY_TARGET 不应包含用户名或密码。");
  }
  if (apiUrl.pathname !== "/" || apiUrl.search || apiUrl.hash) {
    throw new Error("OMM_API_PROXY_TARGET 必须是无路径、查询参数和片段的 API Origin。");
  }
  healthUrl = new URL("/api/health", apiUrl);

  if (await apiHealthy()) {
    await reportReusedApi(apiOrigin);
  } else {
    const binding = localApiBinding();
    if (!binding) {
      throw new Error(`API 代理目标未通过健康检查，且不是可自动启动的本地 HTTP 地址：${apiOrigin}`);
    }
    if (apiUrl.hostname === "localhost") {
      apiUrl.hostname = "127.0.0.1";
      proxyTarget = apiUrl.origin;
      healthUrl = new URL("/api/health", apiUrl);
      if (await apiHealthy()) {
        await reportReusedApi(proxyTarget);
      }
    }
    if (!(await apiHealthy())) {
      await ensureLocalPostgres();
      const python = pythonExecutable();
      if (!python) {
        throw new Error("未找到 Python 虚拟环境。请先按 README 安装根目录 .venv 依赖。");
      }
      console.log(`[dev] 启动 API：${proxyTarget}`);
      const apiChild = start(
        python,
        [
          "-m",
          "uvicorn",
          "omm_api.main:create_app",
          "--factory",
          "--app-dir",
          "backend/api",
          "--host",
          binding.host,
          "--port",
          String(binding.port),
          // 页面的 SSE 长连接永不排空；不设上限时优雅停机会无限等待，
          // 表现为重载/退出后 API 失联（端口被旧进程占死）。
          "--timeout-graceful-shutdown",
          "5",
        ],
        {},
        { zeroExitIsError: true },
      );
      const system = await waitForApi(apiChild);
      if (system.dev_worker_autostart) {
        console.log("[dev] 启动独立工作流 Worker");
        start(python, ["-m", "omm_api.workflow_worker"], {
          env: { ...process.env, OMM_AGENT_NODES: process.env.OMM_AGENT_NODES ?? "mixed" },
        }, { zeroExitIsError: true });
      }
      console.log(`[dev] API 健康检查通过：${healthUrl}${describeCode(system.code)}`);
    }
  }

  const npmExecPath = process.env.npm_execpath;
  if (!npmExecPath || !existsSync(npmExecPath)) {
    throw new Error("缺少 npm_execpath；请通过 `npm run dev` 启动完整开发环境。");
  }
  console.log("[dev] 启动 Web；按 Ctrl+C 同时停止本次启动的服务。");
  const npmArgs = [
    "run",
    "dev",
    "--workspace",
    "@openmathmodel/web",
    "--",
    ...process.argv.slice(2),
  ];
  start(process.execPath, [npmExecPath, ...npmArgs], {
    env: { ...process.env, OMM_API_PROXY_TARGET: proxyTarget },
    windowsHide: true,
  });

  return lifecycle;
}

try {
  process.exitCode = await main();
} catch (error) {
  console.error(`[dev] ${error instanceof Error ? error.message : String(error)}`);
  await stop(1);
  process.exitCode = await lifecycle;
}
