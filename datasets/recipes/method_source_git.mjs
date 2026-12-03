/** Read regular file blobs from pinned GitHub commits without a worktree. */
import { spawn, execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdir, mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";

export function sourcePath({repo, revision, path}) {
  if (typeof repo !== "string" || !/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo) ||
      repo.split("/").some(part => part === "." || part === "..") ||
      typeof revision !== "string" || !/^[0-9a-f]{40}$/.test(revision) ||
      typeof path !== "string" || !path || path !== path.trim() ||
      !path.split("/").every(p => /^[A-Za-z0-9_.-]+$/.test(p) && p !== "." && p !== "..")) {
    throw Error(`Expected an immutable GitHub source: ${repo}/${revision}/${path}`);
  }
  return `https://github.com/${repo}/blob/${revision}/${path}`;
}

function runGit(cwd, args) {
  const windows = process.platform === "win32";
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/^GIT_/i.test(key)));
  Object.assign(env, {GIT_ALLOW_PROTOCOL: "https", GIT_TERMINAL_PROMPT: "0", GIT_CONFIG_NOSYSTEM: "1",
    GIT_CONFIG_GLOBAL: windows ? "NUL" : "/dev/null", GIT_NO_REPLACE_OBJECTS: "1", GIT_LITERAL_PATHSPECS: "1"});
  return new Promise((resolve, reject) => {
    const proc = spawn("git", ["-c", "http.followRedirects=false", "-c", "credential.helper=",
      "-c", "gc.auto=0", ...args], {cwd, env, windowsHide: true, detached: !windows,
      stdio: ["ignore", "pipe", "pipe"]});
    const output = [];
    let error = "", expired = false;
    proc.stdout.on("data", chunk => output.push(chunk));
    proc.stderr.on("data", chunk => { error = (error + chunk.toString()).slice(-2000); });
    const timer = setTimeout(() => {
      expired = true;
      if (windows) {
        execFile(join(process.env.SystemRoot, "System32", "taskkill.exe"), ["/PID", String(proc.pid), "/T", "/F"],
          {windowsHide: true, timeout: 10000}, () => { if (proc.exitCode === null) proc.kill(); });
      } else {
        try { process.kill(-proc.pid, "SIGKILL"); } catch (err) { if (err.code !== "ESRCH") proc.kill(); }
      }
    }, 120000);
    proc.on("error", err => { clearTimeout(timer); reject(err); });
    proc.on("close", code => {
      clearTimeout(timer);
      if (expired) reject(Object.assign(Error(`Git ${args[0]} timed out`), {code: "ETIMEDOUT"}));
      else if (code !== 0) reject(Error(`Git ${args[0]} failed (${code}): ${error.trim()}`));
      else resolve(Buffer.concat(output));
    });
  });
}

async function fetchTree(dir, {repo, revision, paths}, run) {
  const git = (...args) => run(dir, args);
  async function fetch(...args) {
    try {
      await git("fetch", ...args);
    } catch (err) {
      const transportFailure = /connection (?:was )?(?:reset|timed out)|failed to connect to github\.com port 443|econnreset|(?:HTTP(?:\/[\d.]+)?\s+|URL returned error:\s*)(?:502|503|504)\b/i;
      if (!transportFailure.test(err.message)) throw err;
      await delay(500);
      await git("fetch", ...args);
    }
  }
  await mkdir(dir);
  await git("init", "--bare", "--quiet", "--template=");
  await git("remote", "add", "origin", `https://github.com/${repo}.git`);
  await git("config", "remote.origin.promisor", "true");
  await git("config", "remote.origin.partialclonefilter", "blob:none");
  await fetch("--quiet", "--no-tags", "--depth=1", "--filter=blob:none", "origin", revision);
  const head = await git("rev-parse", "--verify", "FETCH_HEAD^{commit}");
  if (head.toString().trim() !== revision) throw Error(`Git commit mismatch: ${repo}@${revision}`);
  const roots = new Set([...paths].map(path => path.split("/")[0]));
  const wanted = new Set([...paths].flatMap(path =>
    path.split("/").map((_, i, parts) => parts.slice(0, i + 1).join("/"))));
  const listing = await git("ls-tree", "-r", "-t", "-z", "--full-tree", revision, "--", ...roots);
  const entries = new Map();
  for (const entry of listing.toString("utf8").split("\0")) {
    if (!entry) continue;
    const row = /^(\d{6}) (blob|tree|commit) ([0-9a-f]{40})\t([\s\S]+)$/.exec(entry);
    if (!row) throw Error(`Invalid Git tree listing: ${repo}@${revision}`);
    if (wanted.has(row[4])) entries.set(row[4], {mode: row[1], oid: row[3], type: row[2]});
  }
  const ids = new Set([...paths].map(path => entries.get(path)).filter(regularBlob).map(entry => entry.oid));
  if (ids.size) {
    try {
      await fetch("--quiet", "--no-tags", "--no-write-fetch-head", "--depth=1",
        "--filter=blob:none", "origin", ...ids);
    } catch (err) {
      const missing = /(?:not our ref|unadvertised object) ([0-9a-f]{40})\b/i.exec(err.message);
      if (!missing || !ids.has(missing[1])) throw err;
      // Retain the named object's error. Other files can still load their own promised blobs.
      for (const entry of entries.values()) if (entry.oid === missing[1]) entry.error = err;
    }
  }
  return entries;
}

const regularBlob = entry => entry?.type === "blob" && ["100644", "100755"].includes(entry.mode);
export class MissingGitFileError extends Error {}

export async function withPinnedGitReader(sources, consume, run = runGit) {
  const groups = new Map();
  for (const source of sources) {
    sourcePath(source);
    const {repo, revision, path} = source;
    const key = `${repo}@${revision}`;
    if (!groups.has(key)) groups.set(key, {repo, revision, paths: new Set(), index: groups.size});
    groups.get(key).paths.add(path);
  }
  const root = await mkdtemp(join(tmpdir(), "omm-method-sources-"));
  try {
    return await consume(async source => {
      const group = groups.get(`${source.repo}@${source.revision}`);
      if (!group?.paths.has(source.path)) throw Error("Git source is outside the pinned catalog");
      const dir = join(root, String(group.index));
      group.tree ??= fetchTree(dir, group, run);
      const tree = await group.tree;
      const entry = tree.get(source.path);
      if (!entry) {
        const parts = source.path.split("/");
        for (let i = 1; i < parts.length; i++) {
          const ancestor = tree.get(parts.slice(0, i).join("/"));
          if (ancestor && ancestor.type !== "tree") throw Error(`Non-directory Git ancestor: ${sourcePath(source)}`);
        }
        throw new MissingGitFileError(`File missing from verified Git tree: ${sourcePath(source)}`);
      }
      if (!regularBlob(entry)) throw Error(`Expected a regular file in Git tree: ${sourcePath(source)}`);
      if (entry.error) throw entry.error;
      const bytes = await run(dir, ["cat-file", "blob", entry.oid]);
      const actual = createHash("sha1").update(`blob ${bytes.length}\0`).update(bytes).digest("hex");
      if (actual !== entry.oid) throw Error(`Git blob identity mismatch: ${sourcePath(source)}`);
      return bytes;
    });
  } finally {
    await rm(root, {recursive: true, force: true, maxRetries: 5, retryDelay: 100});
  }
}
