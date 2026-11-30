import { currentLocale, onLocaleChange } from "../i18n/locale";
import "./chat-outline.css";

/** A local navigator over the rendered conversation; never reads hidden reasoning. */
export function mountChatOutline(root: HTMLElement): () => void {
  const nav = document.createElement("nav");
  nav.className = "chat-outline";
  nav.hidden = true;
  const trigger = document.createElement("div");
  trigger.className = "chat-outline-trigger";
  const marks = document.createElement("span");
  marks.className = "chat-outline-marks";
  trigger.append(marks);
  const panel = document.createElement("div");
  panel.className = "chat-outline-panel";
  panel.id = "main-chat-outline";
  const title = document.createElement("div");
  title.className = "chat-outline-title";
  const list = document.createElement("div");
  list.className = "chat-outline-list";
  panel.append(title, list);
  nav.append(trigger, panel);
  root.append(nav);
  let entries: { target: HTMLElement; label: string; heading: boolean }[] = [];
  let scroller: HTMLElement | null = null;
  let timer = 0;
  let frame = 0;
  let selectedTarget: HTMLElement | null = null;
  const setOpen = (value: boolean): void => {
    nav.classList.toggle("is-open", value);
    for (const mark of marks.children) mark.setAttribute("aria-expanded", String(value));
    panel.hidden = !value;
  };
  const localize = (): void => {
    const label = currentLocale() === "en-US" ? "Conversation outline" : "对话目录";
    nav.setAttribute("aria-label", label);
    title.textContent = label;
  };
  const updateActive = (): void => {
    frame = 0;
    if (!scroller || !entries.length) return;
    const top = scroller.getBoundingClientRect().top + 80;
    let active = 0;
    entries.forEach((entry, index) => {
      if (entry.target.getBoundingClientRect().top <= top) active = index;
    });
    // A click is authoritative even when several final headings share the same
    // clamped scroll position. Smooth-scroll events must not override it.
    const selected = entries.findIndex(entry => entry.target === selectedTarget);
    if (selected >= 0) active = selected;
    Array.from(list.children).forEach((button, index) => {
      if (index === active) button.setAttribute("aria-current", "location");
      else button.removeAttribute("aria-current");
    });
    Array.from(marks.children).forEach((mark, index) => {
      mark.classList.toggle("is-active", index === active);
      if (index === active) mark.setAttribute("aria-current", "location");
      else mark.removeAttribute("aria-current");
    });
  };
  const onScroll = (): void => {
    if (!frame) frame = requestAnimationFrame(updateActive);
  };
  const resumeTracking = (event: Event): void => {
    if (event instanceof KeyboardEvent && !["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "].includes(event.key)) return;
    selectedTarget = null;
    onScroll();
  };
  const bindScroller = (element: HTMLElement | null, attach: boolean): void => {
    if (!element) return;
    if (attach) {
      element.addEventListener("scroll", onScroll, { passive: true });
      for (const type of ["wheel", "touchstart", "pointerdown", "keydown"]) element.addEventListener(type, resumeTracking, { passive: true });
    } else {
      element.removeEventListener("scroll", onScroll);
      for (const type of ["wheel", "touchstart", "pointerdown", "keydown"]) element.removeEventListener(type, resumeTracking);
    }
  };
  const rebuild = (): void => {
    timer = 0;
    const nextScroller = root.querySelector<HTMLElement>(".home-chat-thread, .chat-scroll");
    if (scroller !== nextScroller) {
      bindScroller(scroller, false);
      scroller = nextScroller;
      selectedTarget = null;
      bindScroller(scroller, true);
    }
    const next = Array.from(scroller?.querySelectorAll<HTMLElement>(
      ".user-bubble, .assistant-block h1, .assistant-block h2, .assistant-block h3, .assistant-block h4, .assistant-block h5, .assistant-block h6",
    ) ?? []).filter(target => !target.closest("[hidden], .reply-thinking") && target.getClientRects().length > 0)
      .map(target => {
        const copy = target.cloneNode(true) as HTMLElement;
        copy.querySelectorAll(".user-attachment-chips, .katex-mathml").forEach(node => node.remove());
        const text = (copy.textContent ?? "").replace(/\s+/g, " ").trim();
        return { target, label: text.length > 70 ? `${text.slice(0, 70)}…` : text, heading: target.matches("h1,h2,h3,h4,h5,h6") };
      }).filter(entry => entry.label);
    nav.hidden = !next.length;
    if (!next.length) setOpen(false);
    const changed = next.length !== entries.length || next.some((entry, i) =>
      entry.target !== entries[i]?.target || entry.label !== entries[i]?.label);
    if (changed) {
      entries = next;
      list.replaceChildren();
      marks.replaceChildren();
      for (const entry of entries) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = entry.label;
        button.title = entry.label;
        button.className = entry.heading ? "is-heading" : "is-question";
        const navigate = (): void => {
          if (!scroller) return;
          selectedTarget = entry.target;
          updateActive();
          scroller.scrollTo({
            top: scroller.scrollTop + entry.target.getBoundingClientRect().top - scroller.getBoundingClientRect().top - 24,
            behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth",
          });
        };
        button.addEventListener("click", navigate);
        list.append(button);
        const mark = document.createElement("button");
        mark.type = "button";
        mark.className = entry.heading ? "is-heading" : "is-question";
        mark.setAttribute("aria-label", entry.label);
        mark.setAttribute("aria-controls", panel.id);
        mark.setAttribute("aria-expanded", String(!panel.hidden));
        mark.addEventListener("click", navigate);
        marks.append(mark);
      }
    }
    updateActive();
  };
  const observer = new MutationObserver(records => {
    if (records.every(record => nav.contains(record.target))) return;
    if (!timer) timer = window.setTimeout(rebuild, 120);
  });
  observer.observe(root, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ["hidden"] });
  nav.addEventListener("pointerenter", event => { if (event.pointerType === "mouse") setOpen(true); });
  nav.addEventListener("pointerleave", () => { if (!nav.contains(document.activeElement)) setOpen(false); });
  nav.addEventListener("focusin", () => setOpen(true));
  trigger.addEventListener("keydown", event => {
    if (event.key === "ArrowDown" || event.key === "Tab" && !event.shiftKey) setOpen(true);
  });
  nav.addEventListener("focusout", event => { if (!nav.contains(event.relatedTarget as Node | null)) setOpen(false); });
  nav.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      marks.querySelector<HTMLButtonElement>(".is-active")?.focus();
      setOpen(false);
    }
  });
  const outside = (event: PointerEvent): void => { if (!nav.contains(event.target as Node)) setOpen(false); };
  document.addEventListener("pointerdown", outside);
  window.addEventListener("resize", onScroll);
  const unlisten = onLocaleChange(localize);
  localize();
  setOpen(false);
  rebuild();
  return () => {
    observer.disconnect();
    clearTimeout(timer);
    cancelAnimationFrame(frame);
    bindScroller(scroller, false);
    window.removeEventListener("resize", onScroll);
    document.removeEventListener("pointerdown", outside);
    unlisten();
    nav.remove();
  };
}
