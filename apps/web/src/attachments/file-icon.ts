import iconSheet from "./file-icons.svg?no-inline";
import { describeFormat } from "./formats";

const SVG_NS = "http://www.w3.org/2000/svg";

/** File names are displayed separately, so the artwork is decorative. */
export function createFileIcon(name: string, mimeType = "", size = 18): SVGSVGElement | HTMLElement {
  const format = describeFormat(name, mimeType);
  if (!format.artwork) {
    const fallback = document.createElement("i");
    fallback.className = `ph ph-${format.icon}`;
    fallback.setAttribute("aria-hidden", "true");
    return fallback;
  }

  const svg = document.createElementNS(SVG_NS, "svg");
  svg.classList.add("format-file-icon");
  svg.setAttribute("width", String(size));
  svg.setAttribute("height", String(size));
  svg.setAttribute("viewBox", "0 0 32 32");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("focusable", "false");
  const use = document.createElementNS(SVG_NS, "use");
  use.setAttribute("href", `${iconSheet}#${size <= 20 ? "micro" : "file"}-${format.artwork}`);
  svg.append(use);
  return svg;
}
