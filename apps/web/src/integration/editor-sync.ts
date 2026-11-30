import DOMPurify from "dompurify";
import { readUserPaperDraft } from "../tasks/paper-draft";

interface Draft { revision: number; html: string | null }
interface Pending { base: number; html: string | null }
type Choice = "local" | "remote" | "later";
type Resolve = (revision: number, excerpts: { local: string; remote: string }, choose: (choice: Choice) => void) => void;

function activeRun(params: URLSearchParams): string | null {
  if (params.has("run_id") || params.has("project_id")) return params.get("run_id");
  try { return sessionStorage.getItem("openmathmodel.activeRunId"); } catch { return null; }
}

export function isProjectEditor(): boolean {
  const params = new URL(location.href).searchParams;
  return params.get("demo") !== "1" && (/^proj_[a-f0-9]{32}$/.test(params.get("project_id") ?? "")
    || /^run_[a-f0-9]{32}$/.test(activeRun(params) ?? ""));
}

export function serializeEditor(page: HTMLElement): string {
  const copy = page.cloneNode(true) as HTMLElement;
  for (const formula of copy.querySelectorAll<HTMLElement>("[data-tex]")) {
    formula.textContent = formula.dataset.tex ?? "";
    delete formula.dataset.texDone;
  }
  return copy.innerHTML;
}

function safeBody(html: string): DocumentFragment {
  const fragment = DOMPurify.sanitize(html, {
    RETURN_DOM_FRAGMENT: true, ALLOW_DATA_ATTR: false,
    ALLOWED_TAGS: ["p","div","span","h1","h2","h3","h4","h5","h6","br","hr","strong","b","em","i","u","s","sub","sup","ol","ul","li","blockquote","pre","code","table","thead","tbody","tr","td","th","figure","figcaption","img","font","a","section"],
    ALLOWED_ATTR: ["class","style","src","alt","href","data-label","colspan","rowspan","data-tex","data-tex-inline","data-math","data-display","color","face","size"],
  });
  for (const link of fragment.querySelectorAll("a[href]")) {
    const href = link.getAttribute("href") ?? "";
    if (!/^https?:\/\//i.test(href) && !/^#section-[\w-]+$/.test(href)) link.removeAttribute("href");
  }
  for (const formula of fragment.querySelectorAll<HTMLElement>(".editor-formula[data-tex]")) {
    formula.contentEditable = "false";
  }
  for (const img of fragment.querySelectorAll("img")) {
    if (!/^\/api\/v1\/artifacts\/art_[a-zA-Z0-9_-]+\/download$/.test(img.getAttribute("src") ?? "")) img.removeAttribute("src");
  }
  for (const el of fragment.querySelectorAll<HTMLElement>("[style]")) {
    const old = el.style.cssText;
    el.removeAttribute("style");
    const allowed = document.createElement("span").style;
    allowed.cssText = old;
    for (const key of ["font-family","font-size","font-weight","font-style","text-align","text-decoration","color","background-color","vertical-align"]) {
      const value = allowed.getPropertyValue(key);
      if (value && !/[();{}\\]/.test(value)) el.style.setProperty(key, value);
    }
  }
  return fragment;
}

function validDraft(value: Draft): boolean {
  return value && Number.isSafeInteger(value.revision) && value.revision >= 0 && (value.html === null || typeof value.html === "string");
}

export class EditorSync {
  private revision = 0;
  private endpoint = "";
  private key = "";
  private pending?: Pending;
  private conflict?: Draft;
  private busy = false;
  private loaded = false;
  private persisted = false;
  private resolving = false;
  private lastBackup: string | null = null;
  private legacyKey = "";

  private clearLegacy(): void {
    try { if (this.legacyKey) localStorage.removeItem(this.legacyKey); } catch { /* Storage is optional. */ }
    this.legacyKey = "";
  }

  constructor(private readonly page: HTMLElement, private readonly initial: string,
    private readonly status: (message: string) => void, private readonly refresh: () => void,
    private readonly resolve: Resolve) {}

  private show(message: string): void {
    if (this.page.isConnected) this.status(message);
  }

  private remember(): void {
    if (!this.key) return;
    try {
      if (this.pending) {
        this.lastBackup = JSON.stringify(this.pending);
        sessionStorage.setItem(this.key, this.lastBackup);
        localStorage.setItem(this.key, this.lastBackup);
      } else {
        sessionStorage.removeItem(this.key);
        if (localStorage.getItem(this.key) === this.lastBackup) localStorage.removeItem(this.key);
        this.lastBackup = null;
      }
      this.persisted = true;
    } catch { this.persisted = false; }
  }

  private readPending(): Pending | undefined {
    try {
      this.lastBackup = sessionStorage.getItem(this.key) ?? localStorage.getItem(this.key);
      const raw = JSON.parse(this.lastBackup ?? "null") as Pending | null;
      if (raw && validDraft({ revision: raw.base, html: raw.html })) return raw;
    } catch { /* storage unavailable */ }
    return undefined;
  }

  private display(html: string | null): void {
    if (!this.page.isConnected) return;
    if (html === null) {
      this.page.innerHTML = this.initial;
      delete this.page.dataset.userEdited;
      delete this.page.dataset.stageDraftVersion;
    } else {
      this.page.replaceChildren(safeBody(html));
      this.page.dataset.userEdited = "true";
    }
    this.refresh();
  }

  async start(): Promise<void> {
    if (this.busy || this.loaded || !this.page.isConnected) return;
    this.busy = true;
    try {
      const params = new URL(location.href).searchParams;
      let project = params.get("project_id");
      const run = activeRun(params);
      if (run && /^run_[a-f0-9]{32}$/.test(run)) {
        const response = await fetch("/api/v1/task-runs/" + run);
        if (!response.ok) throw Error();
        project = (await response.json()).project_id;
      }
      if (!project || !/^proj_[a-f0-9]{32}$/.test(project)) throw Error();
      this.endpoint = "/api/v1/projects/" + project + "/paper-draft";
      const response = await fetch(this.endpoint, { cache: "no-store" });
      if (!response.ok) throw Error();
      const remote: Draft = await response.json();
      if (!validDraft(remote)) throw Error();
      if (!this.page.isConnected) return;
      this.key = "openmathmodel.editor.pending." + project;
      const previous = this.readPending();
      let legacy = project === params.get("project_id") ? readUserPaperDraft() : null;
      if (legacy && legacy.html === localStorage.getItem("openmathmodelPaperDraft.v1")) {
        // Historical unscoped copies can belong to another project.
        const stages = run && await fetch("/api/v1/task-runs/" + run + "/stage-outputs");
        if (!stages || !stages.ok || !(await stages.json()).document_draft) legacy = null;
      }
      if (!this.page.isConnected) return;
      const restoreOnly = !previous && !this.pending ? legacy : null;
      // Legacy backups have no base revision. A newer server copy always prompts for a choice.
      if (!this.pending && previous) this.pending = previous;
      if (legacy) this.legacyKey = "openmathmodel.paperDraft.v1." + project;
      if (restoreOnly && this.page.dataset.userEdited !== "true") {
        this.display(restoreOnly.html);
        this.loaded = true;
        this.show("已恢复旧版草稿，点击立即保存可同步");
        return;
      }
      if (this.pending) {
        if (this.page.dataset.userEdited !== "true") this.display(this.pending.html);
        this.revision = this.pending.base;
      } else {
        // Typing before the initial response cannot adopt an unseen server revision.
        this.revision = this.page.dataset.userEdited === "true" ? 0 : remote.revision;
        if (this.page.dataset.userEdited !== "true") {
          if (remote.html !== null) this.display(remote.html);
          this.show("已连接项目草稿 · 版本 " + remote.revision);
        }
      }
      this.loaded = true;
      this.remember();
    } catch { this.show("未连接项目草稿，请重新保存以同步"); }
    finally { this.busy = false; }
    if (this.loaded && this.pending) void this.flush();
  }

  save(html: string | null, manual: boolean): void {
    this.pending = { base: this.revision, html };
    this.remember();
    if (this.conflict) {
      if (manual) this.ask();
      return;
    }
    if (!this.loaded) void this.start();
    else void this.flush();
  }

  private ask(): void {
    const remote = this.conflict;
    if (!remote || this.resolving || !this.page.isConnected) return;
    this.resolving = true;
    const localText = this.pending?.html === null ? "" : this.page.innerText.trim().replace(/\s+/g, " ");
    const remoteText = remote.html === null ? "" : (safeBody(remote.html).textContent ?? "").trim().replace(/\s+/g, " ");
    let offset = 0;
    while (offset < Math.min(localText.length, remoteText.length) && localText[offset] === remoteText[offset]) offset++;
    const start = Math.max(0, offset - 32);
    const excerpt = (s: string) => s ? (start ? "…" : "") + s.slice(start, start + 140) + (s.length > start + 140 ? "…" : "") : "（空白正文）";
    this.resolve(remote.revision, { local: excerpt(localText), remote: excerpt(remoteText) }, choice => {
      this.resolving = false;
      if (choice === "later") return;
      this.conflict = undefined;
      this.revision = remote.revision;
      if (choice === "remote") {
        this.pending = undefined;
        this.remember();
        this.clearLegacy();
        this.display(remote.html);
        this.show("已采用云端版本 " + remote.revision);
      } else {
        this.save(this.pending?.html === null ? null : serializeEditor(this.page), true);
      }
    });
  }

  private async flush(): Promise<void> {
    if (this.busy || !this.pending || this.conflict) return;
    this.busy = true;
    try {
      while (this.pending && this.page.isConnected) {
        const sent: Pending = this.pending;
        const response = await fetch(this.endpoint, { method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ base_revision: sent.base, html: sent.html }) });
        if (response.status === 409) {
          const remote = (await response.json()).details;
          if (!validDraft(remote)) throw Error();
          this.conflict = remote;
          this.show("版本冲突 · 本页编辑已保留");
          this.ask();
          return;
        }
        if (response.status === 422 || response.status === 413) {
          this.show("云端未接受草稿，请检查正文大小并重新保存");
          return;
        }
        if (!response.ok) throw Error();
        const result: Draft = await response.json();
        if (!validDraft(result)) throw Error();
        this.revision = result.revision;
        this.clearLegacy();
        if (this.pending === sent) this.pending = undefined;
        else this.pending.base = this.revision;
        this.remember();
        this.show("已同步到云端 · 版本 " + this.revision);
      }
    } catch { this.show(this.persisted ? "已存本机，云端未同步" : "云端未同步，草稿保留在本页"); }
    finally { this.busy = false; }
  }
}
