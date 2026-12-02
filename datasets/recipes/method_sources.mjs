/** Verify reviewed source passages against immutable upstream files. */
import { createHash, randomUUID } from "node:crypto";
import { mkdir, readFile, rename, rm, writeFile } from "node:fs/promises";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const catalogPath = fileURLToPath(new URL("../knowledge/method-evidence.json", import.meta.url));
const cacheDir = fileURLToPath(new URL("../raw/method-sources/", import.meta.url));
const digest = data => createHash("sha256").update(data).digest("hex");
const isHash = value => typeof value === "string" && /^[a-f0-9]{64}$/.test(value);
const slug = /^[a-z0-9]+(-[a-z0-9]+)*$/;
const filled = value => typeof value === "string" && value.trim() !== "" && value === value.trim();
const locator = ([first, last]) => first === last ? `L${first}` : `L${first}-L${last}`;

export function readEvidenceCatalog() {
  return JSON.parse(readFileSync(catalogPath, "utf8"));
}

export function reviewStatus(observations) {
  const byScope = new Map();
  for (const {scope, value} of observations) {
    if (byScope.has(scope) && byScope.get(scope) !== value) return "conflict";
    byScope.set(scope, value);
  }
  if (new Set(byScope.values()).size > 1) return "scope_dependent";
  return new Set(observations.map(o => o.source_id)).size > 1 ? "agreement" : "single_source";
}

function sourcePath(source) {
  const {repo, revision, path} = source;
  if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo) ||
      !/^[0-9a-f]{40}$/.test(revision) || !filled(path) ||
      !path.split("/").every(p => /^[A-Za-z0-9_.-]+$/.test(p) && p !== "." && p !== "..")) {
    throw Error(`Expected an immutable GitHub source: ${repo}/${revision}/${path}`);
  }
  return `https://github.com/${repo}/blob/${revision}/${path}`;
}

export function attachExternalEvidence(methods, catalog) {
  const external = Object.create(null);
  const locations = new Set();
  for (const [id, src] of Object.entries(catalog.sources)) {
    if (!slug.test(id) || ["omm-method-guide","omm-method-recipes"].includes(id) ||
        !filled(src.title) || !isHash(src.sha256)) throw Error(`Invalid external source: ${id}`);
    const url = sourcePath(src);
    if (locations.has(url)) throw Error(`Duplicate external source: ${url}`);
    locations.add(url);
    external[id] = {title: src.title, url, sha256: src.sha256};
  }
  const ids = new Set();
  const used = new Set();
  for (const {id, method, targets, question, observations} of catalog.reviews) {
    const entry = methods[method];
    if (!Object.hasOwn(methods, method) || !slug.test(id) || ids.has(id) || !filled(question) ||
        !Array.isArray(targets) || !targets.length || !Array.isArray(observations) || !observations.length) {
      throw Error(`Invalid external review: ${id}`);
    }
    ids.add(id);
    const linked = new Set();
    for (const {field, sha256} of targets) {
      const key = `${field}/${sha256}`;
      if (!entry.claims[field]?.some(c => c.sha256 === sha256) || linked.has(key)) {
        throw Error(`Stale or duplicate claim binding: ${id}/${key}`);
      }
      linked.add(key);
    }
    const seen = new Set();
    const rows = observations.map(({source_id, lines, sha256, scope, value, finding}) => {
      const key = JSON.stringify([source_id, scope]);
      if (!Object.hasOwn(external, source_id) || !Array.isArray(lines) || lines.length !== 2 ||
          !lines.every(n => Number.isSafeInteger(n) && n > 0) || lines[1] < lines[0] ||
          !isHash(sha256) || ![scope, value, finding].every(filled) || seen.has(key)) {
        throw Error(`Invalid or duplicate observation: ${id}/${source_id}`);
      }
      seen.add(key);
      used.add(source_id);
      return {source_id, loc: locator(lines), sha256, scope, value, finding};
    });
    (entry.external_reviews ??= []).push({id, question, targets, status: reviewStatus(rows), observations: rows});
  }
  if (used.size !== Object.keys(external).length) throw Error("Unreferenced external source");
  return external;
}

function sourceLines(bytes) {
  const text = new TextDecoder("utf-8", {fatal: true}).decode(bytes).replace(/\r\n/g, "\n");
  const lines = text.split("\n");
  if (lines.at(-1) === "") lines.pop();
  return lines;
}

export function verifyDocument(bytes, id, source, observations) {
  if (digest(bytes) !== source.sha256) throw Error(`Document hash mismatch: ${id}`);
  const lines = sourceLines(bytes);
  for (const {lines: [start, end], sha256} of observations) {
    if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 1 || end < start ||
        end > lines.length || digest(lines.slice(start - 1, end).join("\n")) !== sha256) {
      throw Error(`Passage hash mismatch: ${id}#${locator([start, end])}`);
    }
  }
}

async function upstreamBytes(source) {
  const api = `https://api.github.com/repos/${source.repo}/contents/${source.path}?ref=${source.revision}`;
  const raw = `https://raw.githubusercontent.com/${source.repo}/${source.revision}/${source.path}`;
  const failures = [];
  for (const url of [api, raw]) {
    try {
      const res = await fetch(url, {headers: {"User-Agent": "OpenMathModel-method-audit"},
        signal: AbortSignal.timeout(20000)});
      if (!res.ok) throw Error(`HTTP ${res.status}`);
      if (url === raw) return Buffer.from(await res.arrayBuffer());
      const file = await res.json();
      if (file.encoding !== "base64" || !file.content) throw Error("No GitHub file content");
      const bytes = Buffer.from(file.content, "base64");
      const blob = createHash("sha1").update(`blob ${bytes.length}\0`).update(bytes).digest("hex");
      if (file.path !== source.path || file.sha !== blob) throw Error("GitHub blob identity mismatch");
      return bytes;
    } catch (err) {
      failures.push(err.message);
    }
  }
  throw Error(`Could not fetch ${source.repo}/${source.path}: ${failures.join(", ")}`);
}

export async function verifySources(catalog, {offline = false, preferCache = false, cache = cacheDir} = {}) {
  if (!offline) await mkdir(cache, {recursive: true});
  let documents = 0;
  let passages = 0;
  for (const [id, source] of Object.entries(catalog.sources)) {
    sourcePath(source);
    if (!isHash(source.sha256)) throw Error(`Invalid document digest: ${id}`);
    const rows = catalog.reviews.flatMap(r => r.observations.filter(o => o.source_id === id));
    const stored = join(cache, source.sha256);
    let verified = false;
    if (offline || preferCache) {
      try {
        verifyDocument(await readFile(stored), id, source, rows);
        verified = true;
      } catch (err) {
        if (offline) throw err;
      }
    }
    if (!verified) {
      const bytes = await upstreamBytes(source);
      verifyDocument(bytes, id, source, rows);
      const temp = `${stored}.${randomUUID()}.tmp`;
      try {
        await writeFile(temp, bytes, {flag: "wx"});
        await rename(temp, stored);
      } finally {
        await rm(temp, {force: true});
      }
    }
    documents++;
    passages += rows.length;
  }
  return {documents, observations: passages, mode: offline ? "offline" : preferCache ? "cached" : "upstream"};
}

export function locatePassage(originalLines, candidateLines, range) {
  const [start, end] = range;
  const passage = originalLines.slice(start - 1, end);
  const matches = [];
  for (let i = 0; i <= candidateLines.length - passage.length; i++) {
    if (passage.every((line, offset) => line === candidateLines[i + offset])) {
      matches.push(locator([i + 1, i + passage.length]));
    }
  }
  let status = "changed";
  if (matches.length === 1) status = matches[0] === locator(range) ? "same_lines" : "moved";
  if (matches.length > 1) status = "ambiguous";
  return {status, matches};
}

export async function compareRevision(catalog, id, revision) {
  if (!Object.hasOwn(catalog.sources, id)) throw Error(`Unknown source: ${id}`);
  const original = catalog.sources[id];
  const candidate = {...original, revision};
  const candidateUrl = sourcePath(candidate);
  const observations = catalog.reviews.flatMap(review => review.observations
    .filter(o => o.source_id === id).map(o => ({...o, review: review.id})));
  const before = await readFile(join(cacheDir, original.sha256));
  verifyDocument(before, id, original, observations);
  const after = await upstreamBytes(candidate);
  const originalLines = sourceLines(before);
  const candidateLines = sourceLines(after);
  const passages = observations.map(o => ({
    review: o.review, scope: o.scope, original_loc: locator(o.lines), passage_sha256: o.sha256,
    ...locatePassage(originalLines, candidateLines, o.lines),
  }));
  return {source_id: id, original_url: sourcePath(original), original_sha256: original.sha256,
    candidate_url: candidateUrl, candidate_sha256: digest(after), passages,
    needs_review: passages.some(p => p.status === "changed" || p.status === "ambiguous")};
}
