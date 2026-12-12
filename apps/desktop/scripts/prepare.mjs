import { cpSync, existsSync, lstatSync, mkdirSync, readFileSync, readdirSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { createHash } from "node:crypto";
import { fileURLToPath } from "node:url";
import { resolve } from "node:path";
import { spawnSync } from "node:child_process";

const desktop = fileURLToPath(new URL("..", import.meta.url));
const root = resolve(desktop, "../..");
const target = resolve(desktop, "resources/web");
function run(file, args) {
  const r = spawnSync(file, args, { cwd: root, stdio: "inherit" });
  if (r.error) throw r.error;
  if (r.status !== 0) process.exit(r.status ?? 1);
}

if (!process.argv.includes("--web-only")) {
  run(process.execPath, [process.env.npm_execpath, "run", "build", "--workspace", "@openmathmodel/web"]);
}
const dist = resolve(root, "apps/web/dist");
// Ship the exact production app. Both icon fonts and Chart.js are already
// imported by main.tsx and openmathmodel-ui.ts, so omit redundant CDN requests.
const html = readFileSync(resolve(dist, "index.html"), "utf8")
  // Mark both native platforms before first paint. The browser build stays unchanged.
  .replace(/<html\b/, "<html data-omm-desktop")
  .replace(/<link rel="stylesheet" href="https:\/\/unpkg\.com\/@phosphor-icons\/[^"]+" \/>/, "")
  .replace(/<script defer src="https:\/\/cdn\.jsdelivr\.net\/npm\/chart\.js[^"]+"><\/script>/, "");
if (/(?:src|href)="https?:/i.test(html)) throw new Error("Unexpected external asset in desktop HTML");
// Vite hashes asset names. Never carry files from a previous build into an installer.
const expected = resolve(realpathSync(desktop), "resources/web");
mkdirSync(resolve(target, ".."), { recursive: true });
if (realpathSync(resolve(target, "..")) !== resolve(expected, ".."))
  throw new Error("Desktop resources must be a local build directory");
if (existsSync(target)) {
  if (!lstatSync(target).isDirectory() || realpathSync(target) !== expected)
    throw new Error("Refusing to replace a redirected Web directory");
  rmSync(target, { recursive: true });
}
mkdirSync(target);
cpSync(dist, target, { recursive: true });
writeFileSync(resolve(target, "index.html"), html);
if (process.env.OMM_EXTERNAL_PROBLEM_ARCHIVES === "1") {
  const problems = resolve(target, "problem-files");
  const hashes = {};
  for (const entry of readdirSync(problems, { withFileTypes: true })) {
    if (!entry.isDirectory()) continue;
    const file = resolve(problems, entry.name, "attachments.zip");
    if (!existsSync(file)) continue;
    const data = readFileSync(file);
    const pointer = data.length < 1024 && data.toString().match(
      /^version https:\/\/git-lfs\.github\.com\/spec\/v1\r?\noid sha256:([a-f0-9]{64})\r?\nsize \d+\r?\n?$/
    );
    if (!pointer && data.readUInt32LE(0) !== 0x04034b50) throw new Error("Invalid archive: " + entry.name);
    hashes[entry.name] = pointer ? pointer[1] : createHash("sha256").update(data).digest("hex");
    rmSync(file);
  }
  if (!Object.keys(hashes).length) throw new Error("Missing problem archive hashes");
  writeFileSync(resolve(target, "problem-archives.json"), JSON.stringify(hashes));
}
if (!process.argv.includes("--web-only")) {
  run("uv", ["run", "--no-project", "--managed-python", "--python", "3.12.13", "python",
    "-I", "apps/desktop/scripts/prepare-runtime.py"]);
}
