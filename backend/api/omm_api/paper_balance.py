"""Inspect editor A4 content and balance up to three body pages in one reprint."""

from __future__ import annotations

import io
import re
from collections import Counter
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from pypdf import PdfReader
from pypdf.generic import Destination

if TYPE_CHECKING:
    from .paper_export import DevtoolsCall


# Measure the editor's A4 content box after fonts and images have settled.
# Only static JS is evaluated here. Never interpolate the manuscript.
LAYOUT_CHECK = r"""
(() => {
  const body = document.body;
  const prev = body.style.width;
  const issues = [];
  let wrapped = 0, split = 0;
  try {
    body.style.width = '160mm';
    const limit = body.clientWidth + 2;
    // The editor may split "$$...$$，其中" at the closing delimiter. Attach
    // only leading punctuation from a continuation to the printed equation.
    for (const next of body.querySelectorAll(':scope > .math-block + p.continue')) {
      const node = next.firstChild;
      if (node?.nodeType !== Node.TEXT_NODE || !/^[，。；：]/.test(node.data)) continue;
      const block = next.previousElementSibling;
      const display = block.querySelector(':scope > .katex-display:only-child');
      if (!display || display.querySelector('.tag,.leqno,.katex-error')) continue;
      const original = display.style.display;
      display.style.display = 'inline-block';
      const mark = document.createElement('span');
      mark.textContent = node.data[0];
      block.append(mark);
      if (block.scrollWidth > block.clientWidth ||
          mark.getBoundingClientRect().top >= display.getBoundingClientRect().bottom) {
        mark.remove();
        display.style.display = original;
        continue;
      }
      node.deleteData(0, 1);
      if (!next.children.length && !next.textContent.trim()) next.remove();
    }
    const overflow = el => el.scrollWidth > el.clientWidth + 2 ||
                           el.getBoundingClientRect().width > limit;
    const wide = new Set([...body.children].filter(overflow));
    const fitted = new Set();
    // KaTeX display math starts larger than body text. For a modest spill
    // allow it to approach the body size, leaving inline math and tags alone.
    // Measure the resulting layout. Never clip or hide a failed fit.
    const bodySize = parseFloat(getComputedStyle(body).fontSize);
    for (const block of wide) {
      if (!block.matches('.math-block') || !block.clientWidth ||
          block.querySelector('.tag,.leqno,.katex-error')) continue;
      const math = block.querySelector(':scope > .katex-display:only-child > .katex:only-child');
      if (!math || math.style.fontSize) continue;
      const original = parseFloat(getComputedStyle(math).fontSize);
      const floor = Math.max(bodySize, original * 0.85);
      const target = original * (block.clientWidth - 4) / block.scrollWidth;
      if (!(floor < original && target < original)) continue;
      math.style.fontSize = Math.max(floor, target) + 'px';
      if (overflow(block) || block.scrollWidth > block.clientWidth) {
        math.style.removeProperty('font-size');
      } else {
        fitted.add(block);
      }
    }
    const numeric = /^[+\u2212-]?(?:\d+(?:[.,]\d+)*|\.\d+)(?:[Ee][+-]?\d+)?[%‰]?$/;
    for (const el of wide) {
      if (el.matches('table,p,li,ul,ol,h1,h2,h3,h4,h5,blockquote')) {
        el.style.overflowWrap = 'anywhere';
        if (el.matches('table')) {
          for (const cell of el.querySelectorAll('td,th')) {
            cell.style.paddingInline = '3pt';
            if (numeric.test(cell.textContent.replace(/\u200b/g, '').trim())) {
              cell.style.whiteSpace = 'nowrap';
            }
          }
        }
      }
    }
    const compact = [...wide].filter(el => el.matches('table') && overflow(el));
    for (const table of compact) {
      table.style.fontSize = '9pt';
    }
    // Only split rectangular tables with real headers. Repeat the first
    // column for row alignment. Keep the original if any panel still spills.
    for (const table of compact) {
      if (!overflow(table) || !table.tHead ||
          table.querySelector('[rowspan],[colspan],img,[id],table')) continue;
      const rows = [...table.rows];
      const width = rows[0]?.cells.length;
      if (!width || width < 3 || width * rows.length > 5000 ||
          rows.some(r => r.cells.length !== width)) continue;
      const sizes = [...rows[0].cells].map(cell => cell.getBoundingClientRect().width);
      const bands = [];
      let start = 1, used = sizes[0];
      for (let i = 1; i < width; i++) {
        if (i > start && used + sizes[i] > limit - 4) {
          bands.push([start, i]);
          start = i;
          used = sizes[0];
        }
        used += sizes[i];
      }
      bands.push([start, width]);
      if (bands.length < 2 || bands.length > 16) continue;
      // Balance the last panel without overflowing heterogeneous columns.
      for (let i = bands.length - 1; i > 0; --i) {
        const left = bands[i - 1], right = bands[i];
        let room = limit - 4 - sizes[0] -
            sizes.slice(...right).reduce((total, size) => total + size, 0);
        while (left[1] - left[0] > right[1] - right[0] + 1 && sizes[right[0] - 1] <= room) {
          room -= sizes[--right[0]];
          left[1]--;
        }
      }
      const panels = bands.map(([from, to], index) => {
        const panel = table.cloneNode(true);
        for (const row of panel.rows) {
          for (let i = width - 1; i > 0; i--) if (i < from || i >= to) row.deleteCell(i);
        }
        if (index) panel.createCaption().append('\uff08续表\uff0c首列重复\uff09');
        table.before(panel);
        return panel;
      });
      if (panels.some(overflow)) panels.forEach(panel => panel.remove());
      else {
        table.remove();
        split++;
      }
    }
    // Keep short tables intact without forcing a large table onto a blank
    // page. Tall tables may flow across pages with their repeated header.
    const height = 248 * 96 / 25.4;
    // A display can move to the next page on its own, leaving "…为" at
    // the foot of the previous one. Bind only short, unfinished leads.
    // Skip continuations, explicit breaks and oversized displays.
    const leads = [...body.querySelectorAll(':scope > p + .math-block')].filter(block => {
      const lead = block.previousElementSibling;
      if (lead.className || lead.querySelector('br,img,.katex-error') ||
          !block.querySelector(':scope > .katex-display') || block.querySelector('.katex-error') ||
          !/(?:为|有|如下|满足|可得|得到|定义|下降量|误差|[：:])$/.test(lead.textContent.trim()))
        return false;
      const style = getComputedStyle(lead);
      return style.breakAfter === 'auto' && getComputedStyle(block).breakBefore === 'auto' &&
        lead.getBoundingClientRect().height <= 3 * parseFloat(style.lineHeight) + 2 &&
        block.getBoundingClientRect().height <= height / 4;
    });
    for (const block of leads) block.previousElementSibling.style.breakAfter = 'avoid';
    const tables = [...body.querySelectorAll(':scope > table')];
    const short = tables.filter(t => t.getBoundingClientRect().height <= height / 3);
    for (const table of tables) {
      if (table.tHead) table.tHead.style.breakAfter = 'avoid';
      const rows = table.tBodies[0]?.rows;
      if (!rows?.length) continue;
      rows[0].style.breakBefore = 'avoid';
      if (rows.length >= 4) {
        rows[1].style.breakBefore = 'avoid';
        rows[rows.length - 1].style.breakBefore = 'avoid';
      }
    }
    for (const table of short) table.style.breakInside = 'avoid';
    let heading = '题目';
    for (const el of body.children) {
      if (el.matches('h2')) heading = el.textContent.trim().slice(0, 64);
      const flag = problem => {
        const note = heading + ' · ' + problem;
        if (issues.length < 20 && !issues.includes(note)) issues.push(note);
      };
      if (overflow(el)) flag(el.matches('table') ? '表格超出打印区域' :
          el.querySelector('.katex') ? '含公式的段落超出打印区域' : '正文超出打印区域');
      else if (wide.has(el) && !fitted.has(el)) wrapped++;
      if (el.matches('table') &&
          [...el.rows].some(row => row.getBoundingClientRect().height > height + 2))
        flag('单行表格高度超过一页');
      if (el.matches('.math-block,figure') && el.getBoundingClientRect().height > height + 2)
        flag(el.matches('figure') ? '插图及图注高度超过一页' : '公式高度超过一页');
      if (el.querySelector('.katex-error,.katex [style*="color:#cc0000"]'))
        flag('公式包含无法排版的命令');
      if (el.matches('pre')) continue;
      if (el.textContent.includes('\\')) {
        const prose = el.cloneNode(true);
        prose.querySelectorAll('code,pre,.katex,.katex-error').forEach(n => n.remove());
        if (/\\(?:[dt]?frac|sqrt|begin|mathrm|mathbf|text)\s*\{/.test(prose.textContent))
          flag('正文仍有未渲染的公式源码');
      }
    }
    return {issues, wrapped, split, fitted_formulas: fitted.size,
            kept_tables: short.length, kept_explanations: leads.length, tables: tables.length,
            formulas: document.querySelectorAll('.katex').length};
  } finally {
    body.style.width = prev;
  }
})()
"""


def inspect_print_layout(call: DevtoolsCall) -> dict[str, Any]:
    call("Emulation.setEmulatedMedia", {"media": "print"})
    checked = call(
        "Runtime.evaluate",
        {
            "expression": LAYOUT_CHECK,
            "returnByValue": True,
        },
    )
    data = checked.get("result", {}).get("value")
    if not isinstance(data, dict) or not isinstance(data.get("issues"), list):
        raise ValueError("未能核对打印区域与公式")
    return data


_HEADINGS = """[...document.body.children].filter(el => el.matches('h1,h2,h3,h4,h5'))"""
_OUTLINE = f"""({_HEADINGS}).map(el => [
    el.textContent, el.matches('h2.appendix-heading'),
    el.matches('h2,h3,h4,h5') && !el.matches('.abstract-heading,.appendix-heading')
        && !el.previousElementSibling?.matches('h1,h2,h3,h4,h5')
])"""


def _outline(items: list[Any]) -> Iterator[Destination]:
    for item in items:
        if isinstance(item, list):
            yield from _outline(item)
        else:
            yield item


def _key(text: str) -> str:
    return re.sub(r"[\s\u200b\ufeff]", "", text)


def _fraction(height: float, y: float) -> float:
    # PDF coordinates start at the bottom left. Exclude the 25/24 mm margins.
    return (height - 25 * 72 / 25.4 - y) / (height - 49 * 72 / 25.4)


def _body_text(reader: PdfReader, index: int) -> tuple[float, str] | None:
    """Read actual text baselines. Never infer whitespace from character counts."""
    page = reader.pages[index]
    height = float(page.mediabox.height)
    if not 840 < height < 844 or page.rotation:
        return None
    positions = []
    has_image = False

    def visit(op: bytes, args: Any, cm: list[float], tm: list[float]) -> None:
        nonlocal has_image
        if op in (b"Do", b"INLINE IMAGE"):
            has_image = True
        if op in (b"Tj", b"TJ"):
            y = cm[1] * tm[4] + cm[3] * tm[5] + cm[5]
            pos = _fraction(height, y)
            if 0 <= pos <= 1:  # Excludes the running page number.
                positions.append(pos)

    text = page.extract_text(visitor_operand_before=visit)
    if has_image or not positions:
        return None
    # Keep page numbers out of the join between the two pages.
    lines = text.strip().splitlines()
    if not lines or lines[0].strip() != str(index + 1):
        return None
    return max(positions), _key("".join(lines[1:]))


def _tail(reader: PdfReader, last: int, count: int = 2) -> tuple[list[float], str] | None:
    fills = []
    parts = []
    for index in range(last + 1 - count, last + 1):
        result = _body_text(reader, index)
        if not result:
            return None
        fills.append(result[0])
        parts.append(result[1])
    return fills, "".join(parts)


def _reading_order(reader: PdfReader, last: int, count: int = 2) -> str | None:
    # Chromium paints positioned KaTeX glyphs after the rest of each page.
    # Compare by physical line when the content stream changes order.
    parts = []
    for index in range(last + 1 - count, last + 1):
        text = reader.pages[index].extract_text(
            extraction_mode="layout", layout_mode_space_vertically=False
        )
        lines = text.strip().splitlines()
        if not lines or lines[-1].strip() != str(index + 1):
            return None
        parts.append(_key("".join(lines[:-1])))
    return "".join(parts)


def _page_glyph_rows(page: Any) -> list[list[tuple[float, str, str, float]]]:
    """Physical lines for the three-page case where layout extraction detaches fractions."""
    rows: list[list[tuple[float, str, str, float]]] = []
    fonts = page["/Resources"]["/Font"]
    height = float(page.mediabox.height)
    glyphs: list[tuple[float, float, str, str]] = []
    font = ""

    def visit(op: bytes, args: Any, cm: list[float], tm: list[float]) -> None:
        nonlocal font
        if op == b"Tf":
            ref = fonts[args[0]]
            name = ref.get("/BaseFont") or ref["/FontDescriptor"]["/FontName"]
            font = f"{str(name).split('+')[-1]}:{args[1]}"
        if op in (b"Tj", b"TJ"):
            x = cm[0] * tm[4] + cm[2] * tm[5] + cm[4]
            y = cm[1] * tm[4] + cm[3] * tm[5] + cm[5]
            if 0 <= _fraction(height, y) <= 1:
                glyphs.append((-y, round(x, 2), font, repr(args)))

    page.extract_text(visitor_operand_before=visit)
    if not glyphs:
        return []
    top = None
    for y, x, face, raw in sorted(glyphs):
        # Keep numerator and denominator with their line. The relative
        # vertical offsets below still distinguish their order.
        if top is None or y - top > 10:
            top = y
            rows.append([])
        rows[-1].append((x, face, raw, y - top))
    return rows


def _glyph_rows(reader: PdfReader, last: int) -> list[list[tuple[float, str, str, float]]]:
    rows = []
    for index in range(last - 2, last + 1):
        page_rows = _page_glyph_rows(reader.pages[index])
        if not page_rows:
            return []
        rows.extend(page_rows)
    return rows


def _matching_glyph_rows(original: PdfReader, revised: PdfReader, last: int) -> bool:
    before, after = _glyph_rows(original, last), _glyph_rows(revised, last)
    if not before or len(before) != len(after):
        return False
    for left, right in zip(before, after, strict=True):
        if len(left) != len(right):
            return False
        for a, b in zip(sorted(left), sorted(right), strict=True):
            # Chromium rounds baselines to a CSS pixel (0.75 pt) at page breaks.
            if a[:3] != b[:3] or abs(a[3] - b[3]) > 0.76:
                return False
    return True


def _trailing_paragraph(call: DevtoolsCall, heading: int, previous: float, start: float) -> bool:
    """Move one whole paragraph only when the previous section has prose to spare."""
    if previous - start < 0.26:
        return False
    # Chromium measures in CSS pixels, independently of display scaling.
    # Reject captions, continuations, lists, explicit breaks and grouped blocks.
    expression = r"""
    (() => {
      const tail = HEAD.previousElementSibling;
      const body = document.body;
      if (!tail?.matches('p:not([class]),p[class=""]') ||
          !tail.previousElementSibling?.matches('p:not([class]),p[class=""]') ||
          tail.querySelector('img,svg:not(.katex *),br,math[display="block"]') ||
          getComputedStyle(tail).breakBefore !== 'auto' ||
          getComputedStyle(HEAD).breakBefore !== 'auto') return null;
      const width = body.style.width;
      try {
        body.style.width = '160mm';
        return tail.getBoundingClientRect().height / (248 * 96 / 25.4);
      } finally {
        body.style.width = width;
      }
    })()
    """.replace("HEAD", f"({_HEADINGS})[{heading}]")
    result = call("Runtime.evaluate", {"expression": expression, "returnByValue": True})
    height = result.get("result", {}).get("value")
    return (
        type(height) in (int, float) and 0.07 <= height <= 0.26
        and previous - height >= 0.57 and start + height < 0.88
        and abs(previous - start - 2 * height) <= previous - start - 0.10
    )


def _closing_break(call: DevtoolsCall, left: float, right: float) -> int | None:
    """Find a boundary between plain paragraphs in the final section.

    The live DOM only estimates the height of a trailing block. The PDF
    comparison below is still authoritative for page count, text and fill.
    """
    expression = r"""
    (() => {
      const body = document.body, width = body.style.width;
      const plain = p => p?.matches('p:not([class]),p[class=""]') &&
        !p.querySelector('img,svg:not(.katex *),br,math[display="block"],.katex-error') &&
        getComputedStyle(p).breakBefore === 'auto' &&
        getComputedStyle(p).breakAfter === 'auto';
      try {
        body.style.width = '160mm';
        const nodes = body.children, rows = [];
        const last = body.lastElementChild;
        const bottom = last?.getBoundingClientRect().bottom;
        // Treat simple closing notes as part of the tail. Move their lead-in
        // with them, never introduce a break inside a list or before a bullet.
        const notes = last?.matches('ul:not([class]),ul[class=""]') &&
          !last.querySelector('ul,ol,li > p,table,img,svg,br,math,pre,blockquote') &&
          getComputedStyle(last).breakBefore === 'auto';
        for (let i = nodes.length - (notes ? 2 : 1); i > 0 && rows.length < 12; i--) {
          const p = nodes[i];
          if (!plain(p) || !plain(nodes[i-1])) break;
          const fraction = (bottom - p.getBoundingClientRect().top) / (248 * 96 / 25.4);
          if (fraction > 0.76) break;
          rows.push([i, fraction]);
        }
        return rows;
      } finally {
        body.style.width = width;
      }
    })()
    """
    result = call("Runtime.evaluate", {"expression": expression, "returnByValue": True})
    rows = result.get("result", {}).get("value")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 12:
        return None
    candidates = []
    for row in rows:
        if (not isinstance(row, list) or len(row) != 2 or type(row[0]) is not int
                or not 0 < row[0] < 100_000 or type(row[1]) not in (int, float)
                or not 0 < row[1] <= 0.76):
            return None
        index, height = row
        remaining = left + right - height
        if height >= max(0.33, right + 0.12) and remaining >= 0.48:
            candidates.append((abs(remaining - height), index))
    return min(candidates)[1] if candidates else None


def balance_last_page(
    pdf: bytes,
    call: DevtoolsCall,
    reprint: Callable[[DevtoolsCall], bytes],
    report: dict[str, Any] | None,
) -> bytes:
    reader = PdfReader(io.BytesIO(pdf))
    if len(reader.pages) < 2:
        return pdf
    marks = list(_outline(reader.outline))
    if not marks:
        return pdf
    dom = call("Runtime.evaluate", {"expression": _OUTLINE, "returnByValue": True})
    headings = dom.get("result", {}).get("value")
    titles = [_key(m.title or "") for m in marks]
    if not headings or [_key(h[0]) for h in headings] != titles:
        return pdf
    pages = [reader.get_destination_page_number(m) for m in marks]
    if any(i is None or i < 0 for i in pages):
        return pdf
    end = next((pages[i] for i, h in enumerate(headings) if h[1]), len(reader.pages))
    if end is None or end < 2:
        return pdf
    last = end - 1
    before = _tail(reader, last)
    if not before:
        return pdf
    (left, right), text = before
    if right >= 0.32 or left - right < 0.35:
        return pdf

    def choose(page: int, low: float, high: float, ideal: float) -> tuple[int, float] | None:
        height = float(reader.pages[page].mediabox.height)
        choices = []
        for i, mark in enumerate(marks):
            if pages[i] != page or not headings[i][2] or mark.top is None:
                continue
            start = _fraction(height, float(mark.top))
            if low <= start <= high:
                choices.append((abs(start - ideal), i, start))
        if not choices:
            return None
        _, target, start = min(choices)
        return target, start

    ideal = (left + right) / 2
    choice = choose(last - 1, 0.43, left - 0.08, ideal)
    # Prefer one slightly later heading over reflowing another page, if
    # both tails will be substantial and the difference is within a line.
    if choice and last >= 2 and choice[1] < 0.58:
        later = choose(last - 1, 0.58, min(left - 0.08, left + right - 0.40), ideal)
        if later and abs(later[1] - ideal) <= abs(choice[1] - ideal) + 0.035:
            choice = later
    closing = None
    breaks: dict[int, int] = {}
    if choice:
        target, start = choice
        breaks[last - 1] = target
    else:
        if end != len(reader.pages) or pages[-1] != last - 1 or not headings[-1][2]:
            return pdf
        closing = _closing_break(call, left, right)
        if closing is None:
            return pdf
    paragraph_before = None
    fills = [left, right]
    # Don't just transfer the whitespace to the middle page. Move an earlier
    # section as a whole if it will fit between the two new boundaries.
    if choice and last >= 2 and start < 0.58:
        prior = _tail(reader, last - 2, 1)
        if prior:
            previous = prior[0][0]
            extra = choose(last - 2, 0.62, previous - 0.08, (previous + start) / 2)
            if extra and start + previous - extra[1] < 0.90:
                breaks[last - 2] = extra[0]
            elif not extra:
                first = pages.index(last - 1)
                top = marks[first].top
                height = float(reader.pages[last - 1].mediabox.height)
                if (first < target and headings[first][2] and top is not None
                        and 0 <= _fraction(height, float(top)) < 0.035
                        and _trailing_paragraph(call, first, previous, start)):
                    paragraph_before = first
            if last - 2 in breaks or paragraph_before is not None:
                fills.insert(0, previous)
                text = prior[1] + text
    # Only numeric indices enter JS. The string content is never evaluated.
    operations = [
        f"(({_HEADINGS})[{i}].style.breakBefore = 'page')" for i in breaks.values()
    ]
    if closing is not None:
        operations.append(f"(document.body.children[{closing}].style.breakBefore = 'page')")
    if paragraph_before is not None:
        operations.append(
            f"(({_HEADINGS})[{paragraph_before}].previousElementSibling.style.breakBefore = 'page')"
        )
    expression = " && ".join(operations)
    result = call("Runtime.evaluate", {"expression": expression, "returnByValue": True})
    if result.get("result", {}).get("value") != "page":
        return pdf
    candidate = reprint(call)
    revised = PdfReader(io.BytesIO(candidate))
    if len(revised.pages) != len(reader.pages):
        return pdf
    updated = list(_outline(revised.outline))
    if [_key(m.title or "") for m in updated] != titles:
        return pdf
    expected = [
        n + 1 if n is not None and n in breaks and i >= breaks[n] else n
        for i, n in enumerate(pages)
    ]
    if [revised.get_destination_page_number(m) for m in updated] != expected:
        return pdf
    size = len(fills)
    after = _tail(revised, last, size)
    if not after:
        return pdf
    if after[1] != text:
        reading = _reading_order(reader, last, size)
        if not reading or Counter(after[1]) != Counter(text):
            return pdf
        if reading != _reading_order(revised, last, size) and (
            paragraph_before is None or not _matching_glyph_rows(reader, revised, last)
        ):
            return pdf
    improved = after[0]
    if paragraph_before is not None and min(improved[:2]) < start + 0.04:
        return pdf
    if min(improved) < 0.30 or max(improved) - min(improved) > left - right - 0.12:
        return pdf
    if report is not None:
        if closing is not None:
            report["closing_paragraph_index"] = closing
        if paragraph_before is not None:
            report["paragraph_before_heading"] = paragraph_before
        report.update(
            body_pages=list(range(end - size + 1, end + 1)),
            heading_indices=sorted(breaks.values()),
            before=[round(v, 3) for v in fills],
            after=[round(v, 3) for v in improved],
        )
    return candidate
