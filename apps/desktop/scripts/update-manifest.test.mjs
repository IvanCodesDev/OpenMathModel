import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const signer = fileURLToPath(new URL("../node_modules/@tauri-apps/cli/tauri.js", import.meta.url));
const generator = fileURLToPath(new URL("./update-manifest.mjs", import.meta.url));
const { version } = JSON.parse(readFileSync(new URL("../package.json", import.meta.url)));

test("only publish entries for signed payloads of the requested version", t => {
  const dir = mkdtempSync(join(tmpdir(), "omm signing "));
  const key = join(dir, "test.key");
  const windows = join(dir, "Model Preview-setup.exe");
  const mac = join(dir, "Model-arm64.app.tar.gz");
  t.after(() => {
    for (const path of [key, key + ".pub", windows, windows + ".sig", mac, mac + ".sig"]) {
      rmSync(path, { force: true });
    }
    rmdirSync(dir);
  });
  const env = { ...process.env, TAURI_SIGNING_PRIVATE_KEY_PASSWORD: "" };
  delete env.TAURI_SIGNING_PRIVATE_KEY;
  delete env.TAURI_SIGNING_PRIVATE_KEY_PATH;
  const run = (...args) => spawnSync(process.execPath, args, { env, encoding: "utf8", windowsHide: true });
  const sign = (...args) => {
    const result = run(signer, "signer", ...args);
    assert.equal(result.status, 0, "could not create a disposable signature");
  };
  sign("generate", "--ci", "-w", key);
  env.OMM_DESKTOP_UPDATE_PUBKEY = readFileSync(key + ".pub", "utf8").trim();
  for (const path of [windows, mac]) {
    writeFileSync(path, "sample payload");
    sign("sign", "-f", key, "--app-version", version, path);
  }
  const manifest = (base = "https://example.invalid/downloads/") =>
    run(generator, base, "windows-x86_64=" + windows, "darwin-aarch64=" + mac);
  const result = manifest();
  assert.equal(result.status, 0, result.stderr);
  const feed = JSON.parse(result.stdout);
  assert.equal(feed.version, version);
  assert.equal(feed.platforms["windows-x86_64"].url,
    "https://example.invalid/downloads/Model%20Preview-setup.exe");
  assert.equal(feed.platforms["darwin-aarch64"].signature, readFileSync(mac + ".sig", "utf8").trim());
  assert.notEqual(manifest("http://example.invalid/").status, 0);
  writeFileSync(windows, "changed payload");
  assert.match(manifest().stderr, /Invalid update signature/);
  sign("sign", "-f", key, "--app-version", "0.0.0-test", windows);
  assert.match(manifest().stderr, /Unexpected signed version/);
});
