import { connectSource, disconnectSource, sourceLabels } from "./runtime";
import { workspaceSource } from "./workspace";
import "./composer.css";

type PickerWindow = Window & {
  showDirectoryPicker?: (options: { mode: "readwrite"; id: string }) => Promise<FileSystemDirectoryHandle>;
};
type Menu = (anchor: HTMLElement, items: string[], pick: (item: string) => void) => void;
type Modal = (title: string, body: string, submit: (backdrop: HTMLElement) => void) => HTMLElement;

function renderSources(composer: HTMLElement): void {
  composer.querySelector("[data-device-sources]")?.remove();
  const labels = sourceLabels(composer);
  if (!labels.length) return;
  const tray = document.createElement("div");
  tray.className = "device-sources";
  tray.dataset.deviceSources = "";
  for (const { id, label } of labels) {
    const chip = document.createElement("span");
    chip.className = "composer-context-chip";
    const icon = document.createElement("i");
    icon.className = id === "folder" ? "ph ph-folder-open" : "ph ph-plugs-connected";
    const title = document.createElement("span");
    title.textContent = label;
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "×";
    remove.title = remove.ariaLabel = "断开 " + label;
    remove.addEventListener("click", () => { disconnectSource(composer, id); renderSources(composer); });
    chip.append(icon, title, remove);
    tray.append(chip);
  }
  composer.querySelector(".composer-input-row")?.prepend(tray);
}

export function openAttachmentMenu(anchor: HTMLElement, menu: Menu, modal: Modal, notify: (message: string) => void): void {
  const composer = anchor.closest<HTMLElement>(".composer");
  if (!composer) return;
  const picker = (window as PickerWindow).showDirectoryPicker;
  const options = ["添加文件"];
  if (picker && window.isSecureContext) options.push("连接本地文件夹");
  if (window.isSecureContext) options.push("连接 MCP 工具");
  const addFiles = () => composer.querySelector<HTMLInputElement>(".file-input")?.click();
  if (options.length === 1) { addFiles(); return; }
  function report(error: unknown) {
    if (error instanceof DOMException && error.name === "AbortError") return;
    notify(error instanceof Error ? error.message : String(error));
  }
  menu(anchor, options, item => {
    if (item === "添加文件") { addFiles(); return; }
    if (item === "连接本地文件夹" && picker) {
      void picker.call(window, { mode: "readwrite", id: "omm-workspace" }).then(handle => {
        connectSource(composer, workspaceSource(handle));
        renderSources(composer);
      }).catch(report);
      return;
    }
    modal("连接 MCP 工具", '<label>服务地址<input type="url" name="mcp-url" placeholder="https://example.com/mcp" autocomplete="off"></label>' +
      '<label>访问令牌（可选）<input type="password" name="mcp-token" autocomplete="off"></label>', form => {
      const address = form.querySelector<HTMLInputElement>('[name="mcp-url"]')!.value.trim();
      const token = form.querySelector<HTMLInputElement>('[name="mcp-token"]')!.value.trim();
      void import("./mcp").then(m => m.connectMcp(address, token)).then(source => {
        connectSource(composer, source);
        renderSources(composer);
      }).catch(report);
    });
  });
}
