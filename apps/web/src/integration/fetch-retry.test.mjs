import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";
import { URL } from "node:url";
import { setTimeout } from "node:timers";

const { Response, AbortController, DOMException } = globalThis;

const source = await readFile(new URL("./fetch-retry.ts", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
});
const { fetchJsonWithRetry, fetchWithRetry, parseRetryAfterSeconds, retryDelayMs } =
  await import(`data:text/javascript;charset=utf-8,${encodeURIComponent(outputText)}`);
const read = { enabled: true, method: "GET", idempotent: false };
const write = { enabled: true, method: "POST", idempotent: true };
const temporary = status => new Response(null, { status, headers: { "Retry-After": "0" } });

test("retry budget and server delay are bounded", async () => {
  assert.deepEqual([0, 1, 2].map(i => retryDelayMs(i)), [400, 800, 1600]);
  assert.equal(parseRetryAfterSeconds(" 10 "), 10);
  for (const value of [null, "", "11", "-1", "1.5", "Friday"]) {
    assert.equal(parseRetryAfterSeconds(value), undefined);
  }
  for (const status of [429, 500, 502, 503, 504]) {
    let attempts = 0;
    const result = await fetchWithRetry(async () => { attempts++; return temporary(status); }, read);
    assert.equal(result.status, status);
    assert.equal(attempts, 4);
  }
});

test("POST without a key and opt-out never replay a write", async () => {
  for (const config of [{ ...write, idempotent: false }, { ...write, enabled: false }]) {
    let calls = 0;
    await assert.rejects(fetchJsonWithRetry(async () => {
      calls++;
      throw new TypeError("network");
    }, config), TypeError);
    assert.equal(calls, 1);
    const { response } = await fetchJsonWithRetry(async () => { calls++; return temporary(503); }, config);
    assert.equal(response.status, 503);
    assert.equal(calls, 2);
  }
});

test("network and truncated JSON share one budget, including a keyed POST", async () => {
  let calls = 0;
  const { payload } = await fetchJsonWithRetry(async () => {
    calls++;
    if (calls === 1) throw new TypeError("connection reset");
    if (calls === 2) return new Response('{"id":');
    if (calls === 3) return temporary(502);
    return Response.json({ id: "one" });
  }, write);
  assert.equal(calls, 4);
  assert.deepEqual(payload, { id: "one" });
});

test("permanent errors, no-content success, abort and timeout retain their meaning", async () => {
  for (const status of [204, 400, 401, 403, 404, 409, 422]) {
    let calls = 0;
    const { response, payload } = await fetchJsonWithRetry(async () => {
      calls++;
      return new Response(status === 204 ? null : "proxy", { status });
    }, read);
    assert.equal(calls, 1);
    assert.equal(response.status, status);
    assert.equal(payload, null);
  }
  for (const name of ["AbortError", "TimeoutError"]) {
    const controller = new AbortController();
    let attempts = 0;
    const pending = fetchWithRetry(async () => {
      attempts++;
      return new Response(null, { status: 503, headers: { "Retry-After": "10" } });
    }, { ...read, signal: controller.signal });
    await new Promise(resolve => setTimeout(resolve, 5));
    controller.abort(new DOMException("stop", name));
    await assert.rejects(pending, { name });
    assert.equal(attempts, 1);
  }
});
