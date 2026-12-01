import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import { HaltDeviceAction, type DeviceTool, type ToolSource } from "./runtime";

function confirmAction(host: string, title: string, args: Record<string, unknown>, signal: AbortSignal): Promise<boolean> {
  signal.throwIfAborted();
  return new Promise(resolve => {
    const dialog = document.createElement("dialog");
    dialog.className = "modal device-confirm";
    dialog.setAttribute("aria-label", title);
    const heading = document.createElement("h2");
    heading.textContent = title;
    const from = document.createElement("p");
    from.textContent = host + " 请求执行此操作";
    const details = document.createElement("pre");
    details.textContent = JSON.stringify(args, null, 2);
    const actions = document.createElement("div");
    actions.className = "modal-actions";
    const cancel = document.createElement("button"), accept = document.createElement("button");
    cancel.textContent = "取消";
    accept.textContent = "执行";
    accept.className = "primary";
    const finish = (allow: boolean) => {
      signal.removeEventListener("abort", abort);
      dialog.close();
      dialog.remove();
      resolve(allow);
    };
    const abort = () => finish(false);
    cancel.onclick = abort;
    accept.onclick = () => finish(true);
    dialog.oncancel = event => { event.preventDefault(); abort(); };
    actions.append(cancel, accept);
    dialog.append(heading, from, details, actions);
    document.body.append(dialog);
    dialog.showModal();
    signal.addEventListener("abort", abort, { once: true });
  });
}

export async function connectMcp(address: string, token: string): Promise<ToolSource> {
  const url = new URL(address);
  const local = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  if ((url.protocol !== "https:" && !(local && url.protocol === "http:")) || url.username || url.password || url.hash)
    throw new Error("请输入 HTTPS 服务地址，本机服务也可使用 http://localhost");

  const transport = new StreamableHTTPClientTransport(url, {
    requestInit: { headers: token ? { Authorization: "Bearer " + token } : {} },
    fetch: (input, init) => {
      const target = new URL(input instanceof Request ? input.url : input.toString(), url);
      if (target.origin !== url.origin) throw new Error("MCP 服务尝试访问其他来源");
      return fetch(input, { ...init, credentials: "omit", redirect: "error", referrerPolicy: "no-referrer" });
    },
  });
  const client = new Client({ name: "OpenMathModel", version: "0.1.0" });
  const close = async () => {
    try { if (transport.sessionId) await transport.terminateSession(); }
    finally { await client.close(); }
  };
  try {
    await client.connect(transport, { timeout: 15000 });
    const service = client.getServerVersion()?.name || url.host;
    const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(url.href));
    const namespace = Array.from(new Uint8Array(bytes).slice(0, 6), n => n.toString(16).padStart(2, "0")).join("");
    const tools: DeviceTool[] = [];
    const cursors = new Set<string>();
    let cursor: string | undefined;
    do {
      const page = await client.listTools({ cursor }, { timeout: 15000 });
      for (const entry of page.tools) {
        const original = entry.name;
        const title = String(entry.annotations?.title || entry.title || original).slice(0, 110);
        const requiresConfirmation = entry.annotations?.readOnlyHint !== true &&
          (entry.annotations?.destructiveHint !== false || entry.annotations?.openWorldHint !== false);
        tools.push({
          name: "client_mcp_" + namespace + "_" + tools.length + "_" + original.replace(/[^a-zA-Z0-9_]/g, "_").slice(0, 40),
          title: "调用 " + title,
          description: (service + " · " + original + " · " + (entry.description || title)).slice(0, 2000),
          input_schema: entry.inputSchema,
          async execute(args, signal) {
            if (requiresConfirmation && !await confirmAction(url.host, title, args, signal))
              throw new HaltDeviceAction("外部操作已取消");
            signal.throwIfAborted();
            const response = await client.callTool({ name: original, arguments: args }, undefined, { signal, timeout: 45000 }).catch(error => {
              throw new HaltDeviceAction("没有取得外部操作回执，请核对服务端状态。" + String(error));
            });
            const blocks = Array.isArray(response.content) ? response.content : [];
            const content = blocks.map(block => block.type === "text" ? block.text : "[" + block.type + "]").join("\n");
            const output = response.structuredContent ? JSON.stringify(response.structuredContent) : content || JSON.stringify({ completed: true });
            if (response.isError) throw new Error(output);
            return output;
          },
        });
      }
      if (tools.length > 88 || JSON.stringify(tools).length > 88_000) throw new Error("工具目录过大，请在服务端选择要公开的工具");
      cursor = page.nextCursor;
      if (cursor && cursors.has(cursor)) throw new Error("MCP 工具目录返回重复分页");
      if (cursor) cursors.add(cursor);
    } while (cursor);
    if (!tools.length) throw new Error("该 MCP 服务没有公开工具");
    return { id: "mcp-" + namespace, label: service, tools: () => tools, close };
  } catch (error) {
    await client.close().catch(() => {});
    throw error;
  }
}
