function installWindowFrame(origin, css) {
  if (window !== window.top || location.origin !== origin) return;
  const start = () => {
    if (document.getElementById("omm-caption")) return;
    const style = document.createElement("style");
    style.textContent = css;
    document.head.append(style);

    const frame = document.createElement("div");
    frame.id = "omm-caption";
    frame.role = "group";
    frame.setAttribute("aria-label", "窗口控制");
    const call = action => window.__TAURI_INTERNALS__.invoke("desktop_window", { action });
    const label = (button, name) => {
      button.title = name;
      button.setAttribute("aria-label", name);
    };
    function control(name, action, path) {
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.windowAction = action;
      label(button, name);
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("viewBox", "0 0 12 12");
      svg.setAttribute("aria-hidden", "true");
      const icon = document.createElementNS(svg.namespaceURI, "path");
      icon.setAttribute("d", path);
      svg.append(icon);
      button.append(svg);
      button.addEventListener("click", () => call(action).then(update).catch(report));
      frame.append(button);
      return button;
    }
    const square = "M1.5 1.5h9v9h-9z";
    const restore = "M3.5 3.5v-2h7v7h-2 M1.5 3.5h7v7h-7z";
    control("最小化", "minimize", "M1 6.5h10");
    const maximize = control("最大化", "toggleMaximize", square);
    control("关闭", "close", "M1.5 1.5l9 9m0-9-9 9");
    function update(zoomed) {
      label(maximize, zoomed ? "还原" : "最大化");
      maximize.querySelector("path").setAttribute("d", zoomed ? restore : square);
    }
    function report() {
      console.warn("桌面窗口控制暂时不可用");
    }
    let pending = 0;
    const sync = () => {
      cancelAnimationFrame(pending);
      pending = requestAnimationFrame(() => call("isMaximized").then(update).catch(report));
    };
    window.addEventListener("resize", sync);
    window.addEventListener("focus", sync);
    const menu = event => {
      event.preventDefault();
      call("menu").catch(report);
    };
    document.addEventListener("keydown", event => {
      if (event.key === "F10" && !event.shiftKey && !event.altKey && !event.ctrlKey) menu(event);
    });
    document.addEventListener("contextmenu", event => {
      if (event.target.closest(".brand, .brand-row, .focused-modeling-topbar, #omm-caption") ||
          (event.target.closest(".sidebar") && !event.target.closest("a, button, input, textarea"))) {
        menu(event);
      }
    });
    document.body.append(frame);
    sync();
  };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start, { once: true });
  } else start();
}
