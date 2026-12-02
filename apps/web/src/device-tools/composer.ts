import { connectWorkspace, disconnectWorkspace } from "./runtime";
import { workspaceSource } from "./workspace";
import "./composer.css";

type PickerWindow = Window & {
  showDirectoryPicker?: (options: { mode: "readwrite"; id: string }) => Promise<FileSystemDirectoryHandle>;
};
type Menu = (anchor: HTMLElement, items: string[], pick: (item: string) => void) => void;

function showFolder(composer: HTMLElement, label: string, signal: AbortSignal): void {
  const tray = document.createElement("div");
  tray.className = "device-sources";
  tray.dataset.deviceSources = "";
  const chip = document.createElement("span");
  chip.className = "composer-context-chip";
  const icon = document.createElement("i");
  icon.className = "ph ph-folder-open";
  const title = document.createElement("span");
  title.textContent = label;
  const remove = document.createElement("button");
  remove.type = "button";
  remove.textContent = "×";
  remove.title = remove.ariaLabel = "断开 " + label;
  remove.addEventListener("click", () => disconnectWorkspace(composer));
  chip.append(icon, title, remove);
  tray.append(chip);
  composer.querySelector(".composer-input-row")?.prepend(tray);
  signal.addEventListener("abort", () => tray.remove(), { once: true });
}

export function openAttachmentMenu(anchor: HTMLElement, menu: Menu, notify: (message: string) => void): void {
  const composer = anchor.closest<HTMLElement>(".composer");
  if (!composer) return;
  const picker = (window as PickerWindow).showDirectoryPicker;
  const addFiles = () => composer.querySelector<HTMLInputElement>(".file-input")?.click();
  if (!picker || !window.isSecureContext) {
    addFiles();
    return;
  }
  menu(anchor, ["添加文件", "连接本地文件夹"], item => {
    if (item === "添加文件") {
      addFiles();
      return;
    }
    void picker.call(window, { mode: "readwrite", id: "omm-workspace" }).then(handle => {
      const source = workspaceSource(handle);
      const signal = connectWorkspace(composer, source);
      showFolder(composer, source.label, signal);
    }).catch(error => {
      if (error instanceof DOMException && error.name === "AbortError") return;
      notify(error instanceof Error ? error.message : String(error));
    });
  });
}
