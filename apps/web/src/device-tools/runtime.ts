export type Arguments = Record<string, unknown>;
export interface ToolDescriptor {
  name: string;
  title: string;
  description: string;
  input_schema: Record<string, unknown>;
}

export interface DeviceTool extends ToolDescriptor {
  execute(args: Arguments, signal: AbortSignal): Promise<string>;
}

export interface ToolSource {
  label: string;
  /** Fresh per-turn state, including the file versions actually read by this turn. */
  tools(): DeviceTool[];
}

interface Grant { source: ToolSource; revoked: AbortController }
const grants = new WeakMap<HTMLElement, Grant>();

export function disconnectWorkspace(composer: HTMLElement): void {
  const grant = grants.get(composer);
  if (!grant) return;
  grants.delete(composer);
  grant.revoked.abort();
}

export function connectWorkspace(composer: HTMLElement, source: ToolSource): AbortSignal {
  if (!composer.isConnected) throw new Error("输入框已关闭");
  disconnectWorkspace(composer);
  const revoked = new AbortController();
  grants.set(composer, { source, revoked });
  const release = () => disconnectWorkspace(composer);
  const observer = new MutationObserver(() => { if (!composer.isConnected) release(); });
  observer.observe(document.body, { childList: true, subtree: true });
  window.addEventListener("pagehide", release, { once: true, signal: revoked.signal });
  revoked.signal.addEventListener("abort", () => observer.disconnect(), { once: true });
  return revoked.signal;
}

export interface DeviceSnapshot {
  manifest: { token: string; tools: ToolDescriptor[] };
  execute(name: string, args: Arguments, signal: AbortSignal): Promise<{ ok: boolean; output: string; halt?: boolean }>;
}

export function snapshotTools(composer?: HTMLElement | null): DeviceSnapshot | undefined {
  const grant = composer && grants.get(composer);
  if (!composer?.isConnected || !grant) return;
  const tools = grant.source.tools();
  const catalog = new Map(tools.map(tool => [tool.name, tool]));
  const descriptors = tools.map(({ name, title, description, input_schema }) => ({ name, title, description, input_schema }));
  const token = Array.from(crypto.getRandomValues(new Uint8Array(32)), n => n.toString(16).padStart(2, "0")).join("");
  return {
    manifest: { token, tools: descriptors },
    async execute(name, args, signal) {
      const tool = catalog.get(name);
      if (!tool || !composer.isConnected || grant.revoked.signal.aborted) {
        return { ok: false, halt: true, output: "本轮文件工具不可用" };
      }
      const stop = AbortSignal.any([signal, grant.revoked.signal]);
      try {
        stop.throwIfAborted();
        const output = await tool.execute(args, stop);
        return { ok: true, output: output.length > 22_000 ? output.slice(0, 22_000) + "\n（结果已截断）" : output };
      } catch (error) {
        return { ok: false, halt: stop.aborted,
          output: String(error instanceof Error ? error.message : error).slice(0, 2000) };
      }
    },
  };
}
