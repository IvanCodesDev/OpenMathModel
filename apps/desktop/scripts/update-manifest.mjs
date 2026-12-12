// Combine signed Windows/macOS artifacts after builds. Verify the payload and
// the signed version before writing a static manifest. Never publish files here.
import { createHash, createPublicKey, verify } from "node:crypto";
import { createReadStream, readFileSync } from "node:fs";
import { basename } from "node:path";

function check(valid, message) {
  if (!valid) throw new Error(message);
}
function lines(text) {
  return Buffer.from(text, "base64").toString("utf8").trimEnd().split(/\r?\n/);
}
const [base, ...artifacts] = process.argv.slice(2);
const { version } = JSON.parse(readFileSync(new URL("../package.json", import.meta.url)));
check(URL.canParse(base) && artifacts.length, "Expected HTTPS directory and platform=path pairs.");
const dir = new URL(base);
check(dir.protocol === "https:" && !dir.search && !dir.hash && !dir.username && !dir.password &&
  dir.pathname.endsWith("/"), "Use a public HTTPS directory ending with /");
const pubkey = process.env.OMM_DESKTOP_UPDATE_PUBKEY;
check(pubkey, "OMM_DESKTOP_UPDATE_PUBKEY is required");
const encoded = Buffer.from(lines(pubkey)[1] ?? "", "base64");
check(encoded.length === 42 && encoded.toString("ascii", 0, 2) === "Ed", "Invalid updater public key");
const key = createPublicKey({
  format: "der", type: "spki",
  key: Buffer.concat([Buffer.from("302a300506032b6570032100", "hex"), encoded.subarray(10)]),
});
const platforms = {};
const names = new Set();
for (const pair of artifacts) {
  const pos = pair.indexOf("=");
  const platform = pair.slice(0, pos);
  const file = pair.slice(pos + 1);
  const mac = ["darwin-aarch64", "darwin-x86_64"].includes(platform);
  check((mac && file.endsWith(".app.tar.gz")) ||
    (platform === "windows-x86_64" && file.endsWith("-setup.exe")), "Unexpected update platform or filename");
  const name = basename(file);
  check(!names.has(name) && !platforms[platform], "Duplicate platform or file. Use distinct names per architecture.");
  names.add(name);
  const signature = readFileSync(file + ".sig", "utf8").trim();
  const [, packet, comment, global] = lines(signature);
  const signed = Buffer.from(packet ?? "", "base64");
  check(signed.length === 74 && signed.toString("ascii", 0, 2) === "ED" &&
    signed.subarray(2, 10).equals(encoded.subarray(2, 10)), "Unexpected signing key or algorithm");
  const raw = signed.subarray(10);
  const hash = createHash("blake2b512");
  for await (const data of createReadStream(file)) hash.update(data);
  check(verify(null, hash.digest(), key, raw), "Invalid update signature");
  const prefix = "trusted comment: ";
  check(comment?.startsWith(prefix) && global, "Missing signed metadata");
  const fields = comment.slice(prefix.length);
  check(verify(null, Buffer.concat([raw, Buffer.from(fields)]), key, Buffer.from(global, "base64")),
    "Invalid metadata signature");
  const versions = fields.split("\t").filter(field => field.startsWith("version:"));
  check(versions.length === 1 && versions[0] === "version:" + version, "Unexpected signed version");
  platforms[platform] = { url: new URL(encodeURIComponent(name), dir).href, signature };
}
console.log(JSON.stringify({ version, platforms }, null, 2));
