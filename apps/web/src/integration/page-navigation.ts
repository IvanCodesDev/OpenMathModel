import { t } from "../i18n/locale";
import type { ScreenId } from "../types/screens";

const titles = {
  new: "新任务",
  projects: "我的项目",
  problems: "赛题库",
  papers: "优秀论文",
  methods: "方法库",
};
type Page = keyof typeof titles;

interface ShellNavigation {
  routes: Record<Page, string>;
  prepare: (path: string) => Promise<() => void>;
  markup: (page: Page) => string;
  activate: (page: Page, firstVisit: boolean) => void;
}

interface View {
  main: HTMLElement;
  search: string;
  scroll: Map<Element, [number, number]>;
}

function reduceMotion(): boolean {
  return document.documentElement.dataset.reduceMotion === "on"
    || matchMedia("(prefers-reduced-motion: reduce)").matches;
}

// Stage switches must update the visible panel, history and editor synchronously.
// Animate the newly visible surface without delaying the controller's render.
const entrances = new WeakMap<HTMLElement, Animation>();
export function revealPanel(panel: HTMLElement | null): void {
  if (!panel) return;
  entrances.get(panel)?.cancel();
  if (reduceMotion() || !panel.animate) return;
  const animation = panel.animate(
    [{ opacity: 0.72, transform: "translateY(3px)" }, { opacity: 1, transform: "none" }],
    { duration: 150, easing: "ease-out" },
  );
  entrances.set(panel, animation);
}

// Only the five sidebar destinations share this shell. Keep the
// original React home (including its live composer) and at most four lists.
// Details, task sessions and external links keep normal document navigation.
export function mountShellNavigation(initial: ScreenId, ui: ShellNavigation): void {
  if (!(initial in titles)) return;
  const sidebar = document.querySelector<HTMLElement>(".app-shell > .sidebar");
  const main = document.querySelector<HTMLElement>(".app-shell > main");
  if (!sidebar || !main) return;

  const pages = Object.keys(titles) as Page[];
  const identify = (url: URL) => pages.find(page =>
    url.origin === location.origin && url.pathname === ui.routes[page] && !url.hash
    && (!url.search || (page === "methods" && [...url.searchParams.keys()].every(key => key === "method"))));
  if (identify(new URL(location.href)) !== initial) return;

  let active = initial as Page;
  let current: View = { main, search: location.search, scroll: new Map() };
  const views = new Map<Page, View>([[active, current]]);
  let request = 0;
  let transition: ViewTransition | undefined;
  const busy = () => current.main.querySelector('[data-home-chat="on"], [data-task-start-state="loading"]');

  const visit = async (page: Page, url: URL, push: boolean) => {
    const ticket = ++request;
    transition?.skipTransition();
    if (page === active && location.pathname === url.pathname && (push || current.search === url.search)) return;
    try {
      // Load outside the transition so slow reads never freeze the current page.
      const applyCatalog = await ui.prepare(url.pathname);
      if (ticket !== request || (push && busy())) return;
      const swap = () => {
        if (ticket !== request || (push && busy())) return;
        const cached = views.get(page);
        if (push) {
          current.search = location.search;
          if (cached) url.search = cached.search;
          history.pushState(null, "", url);
        }
        applyCatalog();
        let next = cached;
        if (!next) {
          const template = document.createElement("template");
          template.innerHTML = ui.markup(page);
          const content = template.content.querySelector<HTMLElement>(".app-shell > main");
          if (!content) throw new Error("Missing main content");
          next = { main: content, search: url.search, scroll: new Map() };
          views.set(page, next);
        }
        current.main.replaceWith(next.main);
        current = next;
        active = page;
        current.search = url.search;
        document.body.dataset.screen = page;
        document.title = `OpenMathModel · ${t(titles[page])}`;
        sidebar.querySelectorAll<HTMLAnchorElement>("a.nav-item").forEach(link => {
          link.classList.toggle("active", link.pathname === url.pathname);
        });
        sidebar.querySelector(".new-task-button")?.classList.toggle("active", page === "new");
        ui.activate(page, !cached);
        for (const [node, [left, top]] of current.scroll) {
          if (node.isConnected) node.scrollTo({ left, top, behavior: "instant" });
        }
        current.scroll.clear();
      };
      if (!document.startViewTransition || reduceMotion()
          || (CSS.supports("selector(:active-view-transition)") && document.documentElement.matches(":active-view-transition"))) {
        swap();
        if (!document.startViewTransition && active === page) revealPanel(current.main);
      } else {
        transition = document.startViewTransition(swap);
        // Browsers may skip a snapshot during rapid clicks or a history restore.
        // The DOM update still runs, and its errors are handled separately.
        void transition.ready.catch(() => {});
        await transition.updateCallbackDone;
      }
    } catch {
      // The original URL still works if a lazy chunk or mounting fails.
      if (ticket !== request) return;
      if (!push || location.href === url.href) location.reload();
      else location.assign(url);
    }
  };

  document.addEventListener("scroll", event => {
    const node = event.target;
    if (node instanceof Element && current.main.contains(node)) {
      current.scroll.set(node, [node.scrollLeft, node.scrollTop]);
    }
  }, true);
  sidebar.addEventListener("click", event => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey
        || event.shiftKey || event.altKey || !(event.target instanceof Element) || busy()) return;
    const link = event.target.closest<HTMLAnchorElement>("a.nav-item, a.brand");
    if (link?.target || link?.hasAttribute("download")) return;
    if (!link && !event.target.closest(".new-task-button")) return;
    const url = new URL(link?.href ?? ui.routes.new, location.href);
    const page = identify(url);
    // A direct landing on a directory has no React home to resume yet.
    if (!page || (page === "new" && !views.has("new"))) return;
    event.preventDefault();
    void visit(page, url, true);
  });
  window.addEventListener("popstate", () => {
    const url = new URL(location.href);
    if (url.pathname === ui.routes[active] && url.search === current.search && url.hash) return;
    const page = identify(url);
    if (!page || busy() || (page === "new" && !views.has("new"))) {
      location.reload();
      return;
    }
    void visit(page, url, false);
  });
  window.addEventListener("pagehide", () => { request++; });
}
