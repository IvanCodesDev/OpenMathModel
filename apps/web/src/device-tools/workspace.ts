import type { Arguments, DeviceTool, ToolSource } from "./runtime";

const MAX_TEXT = 4 * 1024 * 1024;
const MAX_COPY = 32 * 1024 * 1024;
const encoder = new TextEncoder();
const text = { type: "string" };
const index = { type: "integer", minimum: 0 };

function stringArg(args: Arguments, key: string): string {
  if (typeof args[key] !== "string") throw new Error("缺少文本参数 " + key);
  return args[key] as string;
}

function parts(path: string, allowRoot = false): string[] {
  if (allowRoot && (path === "" || path === ".")) return [];
  const segments = path.split("/");
  if (path.length > 1024 || segments.some(s => !s || s === "." || s === ".." || /[\\:]/.test(s)
      || Array.from(s).some(c => c.charCodeAt(0) < 32))) throw new Error("请使用所选文件夹内的相对路径");
  return segments;
}

async function directory(root: FileSystemDirectoryHandle, segments: string[]): Promise<FileSystemDirectoryHandle> {
  let dir = root;
  for (const segment of segments) dir = await dir.getDirectoryHandle(segment);
  return dir;
}

async function location(root: FileSystemDirectoryHandle, path: string) {
  const segments = parts(path);
  const name = segments.pop()!;
  return { dir: await directory(root, segments), name };
}

async function find(dir: FileSystemDirectoryHandle, name: string): Promise<FileSystemFileHandle | null> {
  try { return await dir.getFileHandle(name); }
  catch (error) {
    if (error instanceof DOMException && error.name === "NotFoundError") return null;
    throw error;
  }
}

async function digest(file: Blob): Promise<string> {
  const bytes = new Uint8Array(await crypto.subtle.digest("SHA-256", await file.arrayBuffer()));
  return Array.from(bytes, n => n.toString(16).padStart(2, "0")).join("");
}

function transform(files: Record<string, string>, code: string, signal: AbortSignal): Promise<string> {
  signal.throwIfAborted();
  return new Promise((resolve, reject) => {
    const worker = new Worker(new URL("./transform.worker.ts", import.meta.url), { type: "module" });
    const abort = () => { finish(); reject(new Error("转换已取消")); };
    const timeout = window.setTimeout(() => { finish(); reject(new Error("转换超时")); }, 12000);
    function finish() {
      clearTimeout(timeout);
      worker.terminate();
      signal.removeEventListener("abort", abort);
    }
    signal.addEventListener("abort", abort, { once: true });
    worker.onerror = event => { finish(); reject(new Error(event.message || "无法启动本地转换")); };
    worker.onmessage = ({ data }) => { finish(); if (data.error) reject(new Error(data.error)); else resolve(data.output); };
    worker.postMessage({ files, code });
  });
}

function filesystemTools(root: FileSystemDirectoryHandle): DeviceTool[] {
  const versions = new Map<string, string>();

  async function readFile(path: string, limit: number) {
    const { dir, name } = await location(root, path);
    const file = await (await dir.getFileHandle(name)).getFile();
    if (file.size > limit) throw new Error("文件超过本操作的大小限制");
    const sha256 = await digest(file);
    return { file, sha256 };
  }

  async function readText(path: string) {
    const { file, sha256 } = await readFile(path, MAX_TEXT);
    const content = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(await file.arrayBuffer());
    versions.set(path, sha256);
    return { content, bytes: file.size, sha256 };
  }

  async function write(path: string, data: Blob, signal: AbortSignal, createOnly = false) {
    if (data.size > (createOnly ? MAX_COPY : MAX_TEXT)) throw new Error("输出文件过大");
    const { dir, name } = await location(root, path);
    const existing = await find(dir, name);
    const expected = versions.get(path);
    if (existing && (createOnly || !expected)) throw new Error("目标已存在。修改前请先用 read 读取目标文件");
    if (!existing && expected) throw new Error("读取后文件已被移走，请重新检查文件夹");
    async function check(handle: FileSystemFileHandle, version: string) {
      const current = await handle.getFile();
      if (current.size > MAX_COPY || await digest(current) !== version) throw new Error("文件已被修改，请重新读取后再操作");
    }
    if (existing) await check(existing, expected!);
    signal.throwIfAborted();
    const handle = existing ?? await dir.getFileHandle(name, { create: true });
    const initial = expected ?? await digest(new Blob());
    let writer: FileSystemWritableFileStream | undefined;
    try {
      writer = await handle.createWritable();
      await writer.write(data);
      await check(handle, initial);
      signal.throwIfAborted();
      await writer.close();
    } catch (error) {
      await writer?.abort().catch(() => {});
      if (!existing) {
        const current = await find(dir, name);
        if (current && await handle.isSameEntry(current) && (await current.getFile()).size === 0)
          await dir.removeEntry(name).catch(() => {});
      }
      throw error;
    }
    const sha256 = await digest(data);
    await check(handle, sha256);
    versions.set(path, sha256);
    return { path, bytes: data.size, sha256 };
  }

  function tool(name: string, title: string, description: string, properties: Arguments, required: string[],
    execute: DeviceTool["execute"]): DeviceTool {
    return { name: "client_fs_" + name, title, description,
      input_schema: { type: "object", properties, required, additionalProperties: false },
      execute: (args, signal) => {
        const writes = name !== "list" && name !== "read" && (name !== "transform" || args.output !== undefined);
        return writes ? navigator.locks.request("omm-folder:" + root.name, { signal }, () => execute(args, signal))
          : execute(args, signal);
      },
    };
  }

  return [
    tool("list", "列出本地文件", "列出一层目录。path 默认为根目录，按 next 游标分页。", { path: text, offset: index }, [], async args => {
      const dir = await directory(root, parts(String(args.path ?? "."), true));
      const offset = Number(args.offset ?? 0);
      if (!Number.isSafeInteger(offset) || offset < 0) throw new Error("offset 必须是非负整数");
      const entries: { name: string; kind: string }[] = [];
      // File System Access directory iteration is not included in TS's DOM.Iterable library.
      const iterable = dir as FileSystemDirectoryHandle & { values(): AsyncIterable<FileSystemHandle> };
      for await (const entry of iterable.values()) entries.push({ name: entry.name, kind: entry.kind });
      entries.sort((a, b) => a.name.localeCompare(b.name));
      return JSON.stringify({ entries: entries.slice(offset, offset + 80), next: entries.length > offset + 80 ? offset + 80 : null });
    }),
    tool("read", "读取本地文件", "读取 UTF-8 文件（上限 4 MiB）。offset 是字符位置，next 可用于读下一页。", { path: text, offset: index }, ["path"], async args => {
      const { content, bytes, sha256 } = await readText(stringArg(args, "path"));
      const offset = Number(args.offset ?? 0);
      if (!Number.isSafeInteger(offset) || offset < 0) throw new Error("offset 必须是非负整数");
      return JSON.stringify({ content: content.slice(offset, offset + 8000), bytes, sha256, next: content.length > offset + 8000 ? offset + 8000 : null });
    }),
    tool("write", "写入本地文件", "新建 UTF-8 文件或完整替换本轮已读文件，父目录须存在。返回写入后校验的摘要。", { path: text, content: text }, ["path", "content"], async (args, signal) => {
      return JSON.stringify(await write(stringArg(args, "path"), new Blob([stringArg(args, "content")]), signal));
    }),
    tool("edit", "修改本地文件", "将已读文件中唯一匹配的 before 原文替换为 after；不匹配时保留文件。", { path: text, before: text, after: text }, ["path", "before", "after"], async (args, signal) => {
      const path = stringArg(args, "path"), before = stringArg(args, "before"), after = stringArg(args, "after");
      const expected = versions.get(path);
      if (!expected) throw new Error("修改前请先读取文件");
      const current = await readText(path);
      if (current.sha256 !== expected) { versions.delete(path); throw new Error("文件已变化，请重新读取后再操作"); }
      const start = current.content.indexOf(before);
      if (!before || start === -1 || current.content.indexOf(before, start + 1) !== -1) throw new Error("要替换的片段须在文件中唯一匹配");
      const updated = current.content.slice(0, start) + after + current.content.slice(start + before.length);
      return JSON.stringify(await write(path, new Blob([updated]), signal));
    }),
    tool("mkdir", "创建本地目录", "在已有父目录下创建子目录。", { path: text }, ["path"], async (args, signal) => {
      const path = stringArg(args, "path"), { dir, name } = await location(root, path);
      signal.throwIfAborted();
      await dir.getDirectoryHandle(name, { create: true });
      return JSON.stringify({ directory: path });
    }),
    ...(["copy", "move"] as const).map(kind => tool(kind, kind === "copy" ? "复制本地文件" : "移动本地文件",
      "复制或移动单个文件（含二进制，上限 32 MiB），output 必须是不存在的目标路径。移动也可用于改名。",
      { path: text, output: text }, ["path", "output"], async (args, signal) => {
        const path = stringArg(args, "path"), output = stringArg(args, "output");
        const { file, sha256 } = await readFile(path, MAX_COPY);
        const receipt = await write(output, file, signal, true);
        if (kind === "move") {
          try {
            const { dir, name } = await location(root, path);
            const latest = await (await dir.getFileHandle(name)).getFile();
            if (latest.size !== file.size || await digest(latest) !== sha256) throw new Error("原文件已变化");
            signal.throwIfAborted();
            await dir.removeEntry(name);
            versions.delete(path);
          } catch (error) { throw new Error("副本已写入 " + output + "，移除原文件未完成：" + String(error)); }
        }
        return JSON.stringify({ operation: kind, source: path, ...receipt });
      })),
    tool("transform", "处理本地数据", "在隔离 JavaScript 中执行任意同步数据转换。files 是路径到 UTF-8 全文的对象，code 是含 return 的函数体，可返回字符串或 JSON。paths 合计不超过 4 MiB。可选 output 直接写入文件，已有输出须先读。无网络、宿主 API 或包加载。", {
      paths: { type: "array", items: text, maxItems: 32 }, code: text, output: text,
    }, ["paths", "code"], async (args, signal) => {
      if (!Array.isArray(args.paths) || args.paths.length > 32 || !args.paths.every(p => typeof p === "string")) throw new Error("paths 需要最多 32 个相对路径");
      const code = stringArg(args, "code");
      if (code.length > 16000) throw new Error("程序过长");
      const files: Record<string, string> = Object.create(null);
      let bytes = 0;
      for (const path of args.paths as string[]) {
        signal.throwIfAborted();
        const input = await readText(path);
        bytes += input.bytes;
        if (bytes > MAX_TEXT) throw new Error("输入总量超过 4 MiB");
        files[path] = input.content;
      }
      const result = await transform(files, code, signal);
      if (encoder.encode(result).length > MAX_TEXT) throw new Error("转换结果超过 4 MiB");
      return args.output === undefined ? result : JSON.stringify(await write(stringArg(args, "output"), new Blob([result]), signal));
    }),
  ];
}

export function workspaceSource(handle: FileSystemDirectoryHandle): ToolSource {
  return { id: "folder", label: handle.name, tools: () => filesystemTools(handle) };
}
