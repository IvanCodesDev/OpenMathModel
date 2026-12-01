export type Arguments = Record<string, unknown>;
/** The next action requires a new user instruction or confirmation of external state. */
export class HaltDeviceAction extends Error {}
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
  id: string;
  label: string;
  /** Fresh per-turn state, including the file versions actually read by this turn. */
  tools(): DeviceTool[];
  close?(): Promise<void>;
}

interface Grant { source: ToolSource; revoked: AbortController }
const grants = new WeakMap<HTMLElement, Map<string, Grant>>();
const unwatch = new WeakMap<HTMLElement, () => void>();

export function sourceLabels(composer: HTMLElement): Array<{ id: string; label: string }> {
  return Array.from(grants.get(composer)?.values() ?? [], ({ source }) => ({ id: source.id, label: source.label }));
}

export function disconnectSource(composer: HTMLElement, id: string): void {
  const sources = grants.get(composer);
  const grant = sources?.get(id);
  if (!grant) return;
  sources!.delete(id);
  grant.revoked.abort();
  void grant.source.close?.().catch(() => {});
  if (!sources!.size) unwatch.get(composer)?.();
}

export function connectSource(composer: HTMLElement, source: ToolSource): void {
  const sources = grants.get(composer) ?? new Map<string, Grant>();
  if (!composer.isConnected) {
    void source.close?.().catch(() => {});
    throw new Error("输入框已关闭");
  }
  const descriptors = [...Array.from(sources.values(), grant => grant.source).filter(s => s.id !== source.id), source]
    .flatMap(s => s.tools());
  if (descriptors.length > 96 || JSON.stringify(descriptors).length > 98_000) {
    void source.close?.().catch(() => {});
    throw new Error("已连接工具达到本轮上限，请断开部分服务后重试");
  }
  disconnectSource(composer, source.id);
  sources.set(source.id, { source, revoked: new AbortController() });
  grants.set(composer, sources);
  if (!unwatch.has(composer)) {
    const release = () => {
      for (const id of sources.keys()) disconnectSource(composer, id);
      composer.querySelector("[data-device-sources]")?.remove();
    };
    const observer = new MutationObserver(() => { if (!composer.isConnected) release(); });
    observer.observe(document.body, { childList: true, subtree: true });
    window.addEventListener("pagehide", release);
    unwatch.set(composer, () => {
      observer.disconnect();
      window.removeEventListener("pagehide", release);
      unwatch.delete(composer);
    });
  }
}

export interface DeviceSnapshot {
  manifest: { token: string; tools: ToolDescriptor[] };
  execute(name: string, args: Arguments, signal: AbortSignal): Promise<{ ok: boolean; output: string; halt?: boolean }>;
}

export function snapshotTools(composer?: HTMLElement | null): DeviceSnapshot | undefined {
  const grantsHere = composer && grants.get(composer);
  if (!composer?.isConnected || !grantsHere?.size) return;
  const catalog = new Map<string, { tool: DeviceTool; grant: Grant }>();
  const descriptors: ToolDescriptor[] = [];
  for (const grant of grantsHere.values()) {
    for (const { execute, ...descriptor } of grant.source.tools()) {
      catalog.set(descriptor.name, { tool: { ...descriptor, execute }, grant });
      descriptors.push(descriptor);
    }
  }
  const token = Array.from(crypto.getRandomValues(new Uint8Array(32)), n => n.toString(16).padStart(2, "0")).join("");
  return {
    manifest: { token, tools: descriptors },
    async execute(name, args, signal) {
      try {
        const entry = catalog.get(name);
        if (!entry || !composer.isConnected) throw new HaltDeviceAction("工具连接已关闭");
        const stop = AbortSignal.any([signal, entry.grant.revoked.signal]);
        stop.throwIfAborted();
        const output = await entry.tool.execute(args, stop);
        return { ok: true, output: output.length > 22_000 ? output.slice(0, 22_000) + "\n（结果已截断）" : output };
      } catch (error) {
        const aborted = signal.aborted || catalog.get(name)?.grant.revoked.signal.aborted;
        return { ok: false, halt: error instanceof HaltDeviceAction || aborted,
          output: String(error instanceof Error ? error.message : error).slice(0, 2000) };
      }
    },
  };
}
