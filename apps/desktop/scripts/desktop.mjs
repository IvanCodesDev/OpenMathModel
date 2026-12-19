import { existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { resolve } from "node:path";
import { spawnSync } from "node:child_process";

const cwd = fileURLToPath(new URL("..", import.meta.url));
function node(...args) {
  const result = spawnSync(process.execPath, args, { cwd, stdio: "inherit" });
  if (result.error) throw result.error;
  if (result.status !== 0) process.exit(result.status ?? 1);
}
const mode = process.argv[2];
const mac = process.platform === "darwin";
if (!mac && process.platform !== "win32") throw new Error("Build on the target Windows or macOS machine.");
if (!["dev", "build"].includes(mode)) throw new Error("Expected dev or build");
const endpoint = process.env.OMM_DESKTOP_UPDATE_URL;
const pubkey = process.env.OMM_DESKTOP_UPDATE_PUBKEY;
const privateKey = process.env.TAURI_SIGNING_PRIVATE_KEY || process.env.TAURI_SIGNING_PRIVATE_KEY_PATH;
if (endpoint || pubkey || privateKey) {
  const url = URL.canParse(endpoint) ? new URL(endpoint) : null;
  const publicText = Buffer.from(pubkey ?? "", "base64").toString("utf8");
  if (url?.protocol !== "https:" || url.username || url.password || url.hash ||
      !publicText.startsWith("untrusted comment: minisign public key:") ||
      (!privateKey && mode === "build")) {
    throw new Error("Signed builds require an HTTPS endpoint and a Tauri updater key pair.");
  }
}
if (!process.argv.includes("--prepared")) node("scripts/prepare.mjs");
for (const path of ["web/index.html", "runtime/runtime.json", mac ? "runtime/bin/python3" : "runtime/python.exe"]) {
  if (!existsSync(resolve(cwd, "resources", path))) throw new Error("Missing desktop resource: " + path);
}
const config = { bundle: {
  resources: { "../resources/runtime/": "runtime/", "../resources/web/": "web/" },
  createUpdaterArtifacts: Boolean(endpoint && mode === "build"),
  targets: mac ? ["app", "dmg"] : ["nsis"],
}};
if (mac) {
  // Local and CI builds use ad-hoc signing when no Developer ID has been configured.
  config.bundle.macOS = { signingIdentity: process.env.APPLE_SIGNING_IDENTITY || "-" };
}
if (endpoint) {
  config.plugins = { updater: { pubkey, endpoints: [endpoint], requireSignedVersion: true } };
}
const args = [mode, "--config", JSON.stringify(config)];
if (mode === "build") args.push("--", "--locked");
node("node_modules/@tauri-apps/cli/tauri.js", ...args);
