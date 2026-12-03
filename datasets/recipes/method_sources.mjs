/** Verify reviewed source passages against immutable upstream files. */
import { createHash, randomUUID } from "node:crypto";
import { mkdir, readFile, rename, rm, writeFile } from "node:fs/promises";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { MissingGitFileError, sourcePath, withPinnedGitReader } from "./method_source_git.mjs";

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
    if (typeof method !== "string" || !Object.hasOwn(methods, method) ||
        typeof id !== "string" || !slug.test(id) || ids.has(id) || !filled(question) ||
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
      if (typeof source_id !== "string" || !Object.hasOwn(external, source_id) || !Array.isArray(lines) || lines.length !== 2 ||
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
  let missing = 0;
  for (const url of [api, raw]) {
    try {
      const res = await fetch(url, {headers: {"User-Agent": "OpenMathModel-method-audit"},
        signal: AbortSignal.timeout(20000)});
      if (!res.ok) {
        if (res.status === 404) missing++;
        throw Error(`HTTP ${res.status}`);
      }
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
  const message = `Could not fetch ${source.repo}/${source.path}: ${failures.join(", ")}`;
  if (missing === 2) throw new MissingSourceError(message);
  throw Error(message);
}

class MissingSourceError extends Error {}

async function verifiedOriginal(id, source, rows, {offline = false, preferCache = false, cache = cacheDir}, read = upstreamBytes) {
  const url = sourcePath(source);
  if (!isHash(source.sha256)) throw Error(`Invalid document digest: ${id}`);
  // An identical file at a different path or revision still needs its own upstream lookup.
  const stored = join(cache, `${digest(url)}-${source.sha256}`);
  if (offline || preferCache) {
    try {
      const bytes = await readFile(stored);
      verifyDocument(bytes, id, source, rows);
      return bytes;
    } catch (err) {
      if (offline && err.code === "ENOENT") {
        err.message = `No verified copy of ${id} at ${url}; run verify-sources online`;
      }
      if (offline) throw err;
    }
  }
  const bytes = await read(source);
  verifyDocument(bytes, id, source, rows);
  await mkdir(cache, {recursive: true});
  const temp = `${stored}.${randomUUID()}.tmp`;
  try {
    await writeFile(temp, bytes, {flag: "wx"});
    await rename(temp, stored);
  } finally {
    await rm(temp, {force: true});
  }
  return bytes;
}

export async function verifySources(catalog, options = {}) {
  async function verify(read) {
    let documents = 0;
    let passages = 0;
    for (const [id, source] of Object.entries(catalog.sources)) {
      const rows = catalog.reviews.flatMap(r => r.observations.filter(o => o.source_id === id));
      await verifiedOriginal(id, source, rows, options, read);
      documents++;
      passages += rows.length;
    }
    const mode = options.offline ? "offline" : options.preferCache ? "cached" : options.git ? "git" : "upstream";
    return {documents, observations: passages, mode};
  }
  return options.git && !options.offline ? withPinnedGitReader(Object.values(catalog.sources), verify) : verify(upstreamBytes);
}

function passageStarts(lines, passage) {
  const matches = [];
  for (let i = 0; i <= lines.length - passage.length; i++) {
    if (passage.every((line, offset) => line === lines[i + offset])) {
      matches.push(i);
    }
  }
  return matches;
}

function adjacentContext(lines, index, direction) {
  const window = [];
  for (let n = 0; n < 8 && index >= 0 && index < lines.length; n++, index += direction) {
    window.push(lines[index]);
  }
  // Skip empty lines and markup rulers. Keep spelling and indentation of each anchor exact.
  const anchors = window.filter(line => /[\p{L}\p{N}]/u.test(line)).slice(0, 2);
  const edge = (index < 0 || index >= lines.length) && window.every(line => !line.trim());
  return {anchors, edge};
}

function resolveDuplicate(original, candidate, originalStart, passage, matches) {
  const contextAt = (lines, i) => [
    adjacentContext(lines, i - 1, -1), adjacentContext(lines, i + passage.length, 1),
  ];
  const expected = contextAt(original, originalStart);
  if (expected.some(side => !side.anchors.length && !side.edge) ||
      new Set(expected.flatMap(side => side.anchors)).size < 2) return matches;

  // Both flanks must agree. At a file edge the opposite flank must distinguish
  // the text on its own: merely being the first or last copy is not evidence.
  const supported = sides => expected.every(({anchors}, k) =>
    anchors.every((line, n) => line === sides[k].anchors[n]));
  const candidates = matches.filter(i => supported(contextAt(candidate, i)));
  if (candidates.length !== 1) return matches;
  const found = contextAt(candidate, candidates[0]);
  if (expected.some((side, k) => side.edge && !found[k].edge)) return matches;
  if (passageStarts(original, passage).some(i => i !== originalStart && supported(contextAt(original, i)))) {
    return matches;
  }
  return candidates;
}

export function locatePassage(originalLines, candidateLines, range) {
  const [start, end] = range;
  const passage = originalLines.slice(start - 1, end);
  let starts = passageStarts(candidateLines, passage);
  if (starts.length > 1) starts = resolveDuplicate(originalLines, candidateLines, start - 1, passage, starts);
  const matches = starts.map(i => locator([i + 1, i + passage.length]));
  let status = "changed";
  if (matches.length === 1) status = matches[0] === locator(range) ? "same_lines" : "moved";
  if (matches.length > 1) status = "ambiguous";
  return {status, matches};
}

function requiresReview(passage) {
  return passage.status !== "same_lines" && passage.status !== "moved";
}

async function confirmCommit(repo, revision) {
  const url = `https://api.github.com/repos/${repo}/git/commits/${revision}`;
  const res = await fetch(url, {headers: {"User-Agent": "OpenMathModel-method-audit"},
    signal: AbortSignal.timeout(20000)});
  if (!res.ok || (await res.json()).sha !== revision) {
    throw Error(`Could not confirm candidate commit ${repo}@${revision} (HTTP ${res.status})`);
  }
}

async function compareDocument(catalog, id, revision, {cache = cacheDir}, read) {
  const original = catalog.sources[id];
  const candidate = {...original, revision};
  const candidateUrl = sourcePath(candidate);
  const observations = catalog.reviews.flatMap(review => review.observations
    .filter(o => o.source_id === id).map(o => ({...o, review: review.id, method: review.method})));
  const before = await verifiedOriginal(id, original, observations, {cache, preferCache: true}, read);
  let after;
  try {
    after = revision === original.revision ? before : await read(candidate);
  } catch (err) {
    if (err instanceof MissingSourceError) await confirmCommit(original.repo, revision);
    else if (!(err instanceof MissingGitFileError)) throw err;
  }
  const originalLines = sourceLines(before);
  const candidateLines = after && sourceLines(after);
  const candidateHash = after ? digest(after) : null;
  const passages = observations.map(o => {
    const originalLoc = locator(o.lines);
    let match = {status: "file_missing", matches: []};
    if (candidateHash === original.sha256) match = {status: "same_lines", matches: [originalLoc]};
    else if (candidateLines) match = locatePassage(originalLines, candidateLines, o.lines);
    return {method: o.method, review: o.review, scope: o.scope, original_loc: originalLoc,
      passage_sha256: o.sha256, ...match};
  });
  return {source_id: id, original_url: sourcePath(original), original_sha256: original.sha256,
    candidate_url: candidateUrl, candidate_sha256: candidateHash, passages,
    needs_review: passages.some(requiresReview)};
}

function withRevisionReader(entries, revision, options, compare) {
  if (!options.git) return compare(upstreamBytes);
  const sources = entries.flatMap(([, original]) => [original, {...original, revision}]);
  return withPinnedGitReader(sources, compare);
}

export async function compareRevision(catalog, id, revision, options = {}) {
  if (!Object.hasOwn(catalog.sources, id)) throw Error(`Unknown source: ${id}`);
  return withRevisionReader([[id, catalog.sources[id]]], revision, options,
    read => compareDocument(catalog, id, revision, options, read));
}

export async function compareRelease(catalog, repo, revision, options = {}) {
  const entries = Object.entries(catalog.sources).filter(([, source]) => source.repo === repo);
  if (!entries.length) throw Error(`No reviewed sources in repository: ${repo}`);
  sourcePath({...entries[0][1], revision});
  const documents = [];
  const errors = [];
  await withRevisionReader(entries, revision, options, async read => {
    for (const [id] of entries) {
      try {
        documents.push(await compareDocument(catalog, id, revision, options, read));
      } catch (err) {
        errors.push({source_id: id, error: err.message});
      }
    }
  });
  const methodsToReview = new Set(documents.flatMap(doc =>
    doc.passages.filter(requiresReview).map(p => p.method)));
  return {repo, revision, complete: errors.length === 0, needs_review: methodsToReview.size > 0,
    methods_to_review: [...methodsToReview].sort(), documents, errors};
}
