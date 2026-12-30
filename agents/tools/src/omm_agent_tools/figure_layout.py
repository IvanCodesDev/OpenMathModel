"""Measure text and legends during export, in physical points on the final page."""

from __future__ import annotations

import hashlib
import io
import itertools
import json
import math
import os
import re
import runpy
import sys
from collections import Counter
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cached_property, wraps
from importlib.machinery import PathFinder
from pathlib import Path
from urllib.parse import unquote


def _titles(figure, name="figure"):
    if not figure.get_visible():
        return
    yield name, getattr(figure, "_suptitle", None)
    for i, ax in enumerate(figure.axes, 1):
        if not ax.get_visible() or ax.get_figure() is not figure:
            continue
        for attr, loc in (("title", "center"), ("_left_title", "left"), ("_right_title", "right")):
            yield f"{name}.axes[{i}].{loc}", getattr(ax, attr, None)
    for i, subfigure in enumerate(getattr(figure, "subfigs", ()), 1):
        yield from _titles(subfigure, f"{name}.subfigure[{i}]")


def measure_titles(figure, renderer):
    """Measure only visible titles, in physical points, on the actual export renderer."""
    from matplotlib.colors import to_rgba

    points = renderer.points_to_pixels(1)
    titles = []
    for label, artist in _titles(figure):
        if artist is None or not artist.get_visible():
            continue
        text = artist.get_text().strip()
        if text and to_rgba(artist.get_color(), artist.get_alpha())[3]:
            bounds = artist.get_window_extent(renderer).extents / points
            titles.append((label, text, bounds))
    return _measure_bounds(titles)


def _plot_items(figure, drawn, renderer):
    from matplotlib.legend import Legend
    from matplotlib.ticker import FixedFormatter

    if not figure.get_visible():
        return

    def rendered(artist):
        return (
            artist in drawn if drawn is not None else getattr(artist, "_renderer", None) is renderer
        )

    for name in ("x", "y"):
        yield "axis." + name, getattr(figure, f"_sup{name}label", None)
    axes = [ax for ax in figure.axes if ax.get_figure() is figure]
    legends = [*figure.legends, *(a for a in figure.artists if isinstance(a, Legend))]
    for ax in axes:
        if not ax.get_visible():
            continue
        axes.extend(ax.child_axes)
        legends.extend(a for a in ax.get_children() if isinstance(a, Legend))
        if drawn is not None and ax.patch in drawn and ax.patch.get_facecolor()[3] == 1:
            yield "panel", ax.patch
        if getattr(ax, "_axis3don", ax.axison):
            for name in ("x", "y", "z"):
                axis = getattr(ax, name + "axis", None)
                if axis is not None and axis.get_visible():
                    yield "axis." + name, axis.label
                    # Work from the tick artists already used in this draw. Asking
                    # for new ticks invokes user-supplied locators and formatters.
                    for attr, formatter in (
                        ("majorTicks", axis.get_major_formatter()),
                        ("minorTicks", axis.get_minor_formatter()),
                    ):
                        lookup = getattr(getattr(formatter, "func", None), "func", None)
                        named = (
                            isinstance(formatter, FixedFormatter)
                            or type(formatter).__name__ == "StrCategoryFormatter"
                            or getattr(lookup, "__name__", "") == "_format_with_dict"
                        )
                        for tick in vars(axis).get(attr, ()):
                            for artist in (tick.label1, tick.label2):
                                if rendered(artist):
                                    yield ("category." if named else "tick.") + name, artist
                    if rendered(axis.offsetText):
                        yield "tick." + name, axis.offsetText
    for legend in dict.fromkeys(legends):
        if legend.get_visible():
            if any(rendered(t) for t in legend.get_texts()):
                yield "legend.keys", legend
            for artist in (legend.get_title(), *legend.get_texts()):
                if rendered(artist):
                    yield "legend", artist
            frame = legend.get_frame()
            if (
                drawn is not None
                and frame in drawn
                and frame.get_visible()
                and frame.get_facecolor()[3] == 1
            ):
                yield "legend.frame", legend
    for subfigure in getattr(figure, "subfigs", ()):
        yield from _plot_items(subfigure, drawn, renderer)


def _ink_path(artist, renderer, scale):
    """Use the actual line baselines and glyph outlines, excluding alignment whitespace."""
    from matplotlib.path import Path as GlyphPath
    from matplotlib.textpath import TextToPath
    from matplotlib.transforms import Affine2D

    paths = TextToPath()
    anchor = artist.get_transform().transform(artist.get_unitless_position())
    font = artist.get_fontproperties()
    glyphs = []
    for line, _, *offset in artist._get_layout(renderer)[1]:
        if not line.strip():
            continue
        # Matplotlib 3.11 groups the two offsets into one tuple.
        dx, dy = offset[0] if len(offset) == 1 else offset
        text, ismath = artist._preprocess_math(line)
        vertices, codes = paths.get_text_path(font, text, ismath=ismath)
        if len(vertices):
            transform = (
                Affine2D()
                .scale(font.get_size_in_points() / paths.FONT_SCALE)
                .rotate_deg(artist.get_rotation())
                .translate((anchor[0] + dx) / scale, (anchor[1] + dy) / scale)
            )
            glyphs.append(GlyphPath(vertices, codes).transformed(transform))
    return GlyphPath.make_compound_path(*glyphs) if glyphs else None


def _outside(box, clip):
    return {
        edge: round(distance, 2)
        for edge, distance in zip(
            ("left", "bottom", "right", "top"),
            (clip[0] - box[0], clip[1] - box[1], box[2] - clip[2], box[3] - clip[3]),
            strict=True,
        )
        if distance > 0.5
    }


def _with_axis_labels(row, labels, complete):
    row["axis_labels"] = [{"axis": axis, "text": text} for axis, text, _, _ in labels]
    row["clipped_labels"] = [
        {"axis": axis, "text": text, "outside_pt": excess}
        for axis, text, box, clip in labels
        if (excess := _outside(box, clip))
    ]
    if row["status"] != "overlap":
        if row["clipped_labels"]:
            row["status"] = "clipped"
        elif not complete:
            row["status"] = "unverified"
    return row


@dataclass
class _Guide:
    kind: str
    text: str
    box: tuple
    clip: tuple
    order: int
    make_path: Callable | None = None
    corners: tuple = ()
    category: bool = False

    @cached_property
    def ink(self):
        try:
            return self.make_path() if self.make_path is not None else None
        except (ArithmeticError, AttributeError, RuntimeError, TypeError, ValueError):
            return None

    def label(self):
        return {"kind": self.kind, "text": self.text}


def _intersection(a, b):
    return max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])


def _oriented_overlap(a, b):
    """Grid reports physical corners for rotated labels. Project onto each edge normal."""

    def vertices(g):
        x0, y0, x1, y1 = g.box
        return g.corners or ((x0, y0), (x1, y0), (x1, y1), (x0, y1))

    first, second = vertices(a), vertices(b)
    for polygon in (first, second):
        for p, q in ((polygon[0], polygon[1]), (polygon[1], polygon[2])):
            nx, ny = p[1] - q[1], q[0] - p[0]
            left = [nx * x + ny * y for x, y in first]
            right = [nx * x + ny * y for x, y in second]
            if min(max(left), max(right)) - max(min(left), min(right)) <= 2 * math.hypot(nx, ny):
                return False
    return True


def _guide_findings(row, guides):
    clipped = []
    visible = []
    keys = []
    for guide in guides:
        if (excess := _outside(guide.box, guide.clip)) and guide.kind not in {
            "legend.frame",
            "panel",
        }:
            if guide.kind in {"legend", "legend.key"} or guide.kind.startswith("tick."):
                clipped.append({**guide.label(), "outside_pt": excess})
        elif guide.kind == "legend.key":
            keys.append(guide)
        else:
            visible.append((_intersection(guide.box, guide.clip), guide))
    overlaps = []
    active = []
    covers = {"legend.frame", "panel"}
    for box, guide in sorted(visible, key=lambda pair: pair[0][0]):
        if guide.kind in covers:
            for key in keys:
                if guide.order <= key.order:
                    continue
                # A line or point key can have no area. Its complete footprint must
                # lie inside the opaque painted region before declaring it hidden.
                x0, y0, x1, y1 = key.box
                if min(x0 - box[0], y0 - box[1], box[2] - x1, box[3] - y1) <= 0.5:
                    continue
                corners = ((x0, y0), (x0, y1), (x1, y1), (x1, y0))
                if guide.ink is not None and not guide.ink.contains_points(corners).all():
                    continue
                overlaps.append(
                    {
                        "first": key.label(),
                        "second": guide.label(),
                        "width_pt": round(x1 - x0, 2),
                        "height_pt": round(y1 - y0, 2),
                    }
                )
        active = [(b, g) for b, g in active if b[2] > box[0] + 0.5]
        for other_box, other in active:
            if not any(g.kind.startswith(("tick.", "legend")) for g in (other, guide)):
                continue
            region = _intersection(box, other_box)
            width, height = region[2] - region[0], region[3] - region[1]
            if min(width, height) <= 0.5:
                continue
            if guide.kind in covers or other.kind in covers:
                frame, text = (guide, other) if guide.kind in covers else (other, guide)
                if text.kind in covers or frame.order <= text.order:
                    continue
            if any(g.make_path is not None and g.ink is None for g in (guide, other)):
                if row["status"] == "checked":
                    row["status"] = "unverified"
                continue
            if other.ink is not None and guide.ink is not None:
                if not other.ink.intersects_path(guide.ink, filled=True):
                    continue
            elif min(width, height) < 2:
                # R's device metrics include side bearings. Subtle contacts
                # between text boxes alone do not establish an obstruction.
                continue
            elif (guide.corners or other.corners) and not _oriented_overlap(guide, other):
                continue
            overlaps.append(
                {
                    "first": other.label(),
                    "second": guide.label(),
                    "width_pt": round(width, 2),
                    "height_pt": round(height, 2),
                }
            )
        active.append((box, guide))
    row["tick_counts"] = dict(Counter(g.kind for g in guides if g.kind.startswith("tick.")))
    row["legend_labels"] = [g.text for g in guides if g.kind == "legend"]
    row["legend_keys"] = list(dict.fromkeys(g.text for g in guides if g.kind == "legend.key"))
    row["category_ticks"] = [g.label() for g in guides if g.category]
    row["clipped_guides"], row["guide_overlaps"] = clipped, overlaps
    if overlaps:
        row["status"] = "overlap"
    elif clipped and row["status"] != "overlap":
        row["status"] = "clipped"
    return row


def _legend_keys(legend, renderer, scale, clip, drawn):
    from matplotlib.collections import PathCollection
    from matplotlib.colors import to_rgba
    from matplotlib.lines import Line2D
    from matplotlib.markers import MarkerStyle
    from matplotlib.patches import Patch
    from matplotlib.path import get_path_collection_extents
    from matplotlib.transforms import Bbox

    handles = getattr(legend, "legend_handles", None)
    if handles is None:
        handles = legend.legendHandles
    for artist, label in zip(handles, legend.get_texts(), strict=False):
        if artist is None or not artist.get_visible() or artist.get_alpha() == 0:
            continue
        if isinstance(artist, Line2D):
            line = (
                artist.get_linestyle() not in ("None", "", " ")
                and artist.get_linewidth() > 0
                and to_rgba(artist.get_color(), artist.get_alpha())[3]
            )
            marker = (
                artist.get_marker() not in ("None", None, "", " ") and artist.get_markersize() > 0
            )
            if marker:
                marker = any(
                    to_rgba(c, artist.get_alpha())[3]
                    for c in (artist.get_markeredgecolor(), artist.get_markerfacecolor())
                )
            boxes = []
            path = artist.get_path().transformed(artist.get_transform())
            if line:
                boxes.append(path.get_extents())
            if marker:
                positions = path.vertices
                every = artist.get_markevery()
                if isinstance(every, int) and every > 0:
                    positions = positions[::every]
                elif isinstance(every, (list, slice)):
                    positions = positions[every]
                elif every is not None:
                    positions = ()
                style = MarkerStyle(artist.get_marker())
                shape = style.get_path().get_extents(style.get_transform()).extents
                dx0, dy0, dx1, dy1 = shape * (artist.get_markersize() * scale)
                boxes.extend(
                    Bbox.from_extents(x + dx0, y + dy0, x + dx1, y + dy1) for x, y in positions
                )
            if not boxes:
                continue
            box = Bbox.union(boxes)
        elif isinstance(artist, PathCollection):
            if not any(c[3] for c in (*artist.get_facecolors(), *artist.get_edgecolors())):
                continue
            tr, offset_tr, offsets, paths = artist._prepare_points()
            if not paths or not len(offsets):
                continue
            box = get_path_collection_extents(
                tr, paths, artist.get_transforms(), offsets, offset_tr
            )
        elif isinstance(artist, Patch):
            if not (artist.get_facecolor()[3] or artist.get_edgecolor()[3]):
                continue
            box = artist.get_window_extent(renderer)
        else:
            continue
        if all(map(math.isfinite, box.extents)):
            # Legend draws its handle and label together, after its own frame.
            yield _Guide(
                "legend.key",
                label.get_text(),
                box.extents / scale,
                clip,
                drawn.get(label, 0) if drawn is not None else 0,
            )


def measure_layout(figure, renderer, drawn=None):
    from matplotlib.colors import to_rgba
    from matplotlib.transforms import Affine2D, Bbox

    row = measure_titles(figure, renderer)
    scale = renderer.points_to_pixels(1)
    labels, guides = [], []
    complete = True
    titles = (("title", artist) for _, artist in _titles(figure))
    for role, artist in itertools.chain(_plot_items(figure, drawn, renderer), titles):
        if artist is None or not artist.get_visible():
            continue
        if role == "legend.keys":
            try:
                guides.extend(
                    _legend_keys(artist, renderer, scale, figure.bbox.extents / scale, drawn)
                )
            except (ArithmeticError, AttributeError, TypeError, ValueError):
                complete = False
            continue
        if role in {"legend.frame", "panel"}:
            frame = artist.get_frame() if role == "legend.frame" else artist
            if frame.get_clip_on() and frame.get_clip_path() is not None:
                complete = False
                continue
            clip = figure.bbox.extents / scale
            if frame.get_clip_on() and frame.get_clip_box() is not None:
                clip = _intersection(clip, frame.get_clip_box().extents / scale)
            path = frame.get_path().transformed(frame.get_transform())
            path = path.transformed(Affine2D().scale(1 / scale))
            text = (
                " / ".join(t.get_text() for t in artist.get_texts())
                if role == "legend.frame"
                else (artist.axes.get_title() if artist.axes else "") or "子图"
            )
            guides.append(
                _Guide(
                    role,
                    text,
                    path.get_extents().extents,
                    clip,
                    drawn[frame],
                    lambda p=path: p,
                )
            )
            continue
        text = artist.get_text().strip()
        if not text or not to_rgba(artist.get_color(), artist.get_alpha())[3]:
            continue
        try:
            clip = figure.bbox
            if artist.get_clip_on() and artist.get_clip_path() is not None:
                complete = False
                continue
            if artist.get_clip_on() and artist.get_clip_box() is not None:
                # A disjoint rectangle hides the entire label as well.
                restricted = artist.get_clip_box()
                clip = Bbox.from_extents(
                    max(clip.x0, restricted.x0),
                    max(clip.y0, restricted.y0),
                    min(clip.x1, restricted.x1),
                    min(clip.y1, restricted.y1),
                )
            clip = clip.extents / scale
            box = artist.get_window_extent(renderer).extents / scale
            if not all(math.isfinite(x) for x in (*box, *clip)):
                complete = False
                continue
            can_measure_ink = not artist.get_usetex() and not artist.get_path_effects()
            category = role.startswith("category.")
            if category:
                role = "tick." + role[-1]
            guide = _Guide(
                role,
                text,
                box,
                clip,
                drawn.get(artist, 0) if drawn is not None else 0,
                (lambda a=artist: _ink_path(a, renderer, scale)) if can_measure_ink else None,
            )
            guide.category = category and _named_tick(text)
            if _outside(box, clip):
                if not can_measure_ink:
                    complete = False
                    continue
                if guide.ink is None:
                    complete = False
                    continue
                guide.box = guide.ink.get_extents().extents
            if role.startswith("axis."):
                labels.append((role[-1], text, guide.box, clip))
            if can_measure_ink:
                guides.append(guide)
            else:
                complete = False
        except (ArithmeticError, AttributeError, RuntimeError, TypeError, ValueError):
            complete = False
    return _guide_findings(_with_axis_labels(row, labels, complete), guides)


def _measure_bounds(titles):
    """Compare (role, text, bounds) from the same page in physical points."""
    overlaps = []
    minimum_gap = None
    for first, second in itertools.combinations(titles, 2):
        a, b = first[2], second[2]
        width = min(a[2], b[2]) - max(a[0], b[0])
        if width <= 0.5:
            continue
        gap = max(a[1], b[1]) - min(a[3], b[3])
        minimum_gap = gap if minimum_gap is None else min(gap, minimum_gap)
        # Sub-point contact varies slightly between font renderers.
        if gap < -0.5:
            overlaps.append(
                {
                    "first": first[0],
                    "first_text": first[1],
                    "second": second[0],
                    "second_text": second[1],
                    "width_pt": round(width, 2),
                    "height_pt": round(-gap, 2),
                }
            )
    return {
        "status": "overlap" if overlaps else "checked",
        "title_count": len(titles),
        "title_labels": [text for _, text, _ in titles],
        "minimum_vertical_gap_pt": round(minimum_gap, 2) if minimum_gap is not None else None,
        "overlaps": overlaps,
    }


def _digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(131072), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _named_tick(text):
    # Continuous axes may change density or numeric precision during a repair.
    try:
        float(text.strip().replace("\N{MINUS SIGN}", "-"))
        return False
    except ValueError:
        return any(ch.isalpha() for ch in text)


def read_r_layouts(scratch):
    """Each closed R device page has its own digest and URL-escaped UTF-8 labels."""
    records = []
    for receipt in sorted(scratch.glob("*.tsv")):
        try:
            lines = receipt.read_text(encoding="utf-8").splitlines()
            path, digest, coverage = lines[0].split("\t")
            if digest == "snapshot":
                # Base R before tools::sha256sum. Match the bytes that existed at close.
                digest = _digest(receipt.with_suffix(".bin"))
            if len(digest) != 64:
                continue
            titles, labels, guides = [], [], []
            for line in lines[1:]:
                role, text, *fields = line.split("\t")
                category = role in {"category.x", "category.y"}
                if category:
                    role = "tick." + role[-1]
                coords = tuple(map(float, fields))
                if not all(map(math.isfinite, coords)):
                    raise ValueError("non-finite figure coordinates")
                if role in {"axis.x", "axis.y"} and len(coords) == 8:
                    labels.append((role[-1], unquote(text), coords[:4], coords[4:]))
                    guides.append(_Guide(role, unquote(text), coords[:4], coords[4:], len(guides)))
                elif role in {
                    "tick.x",
                    "tick.y",
                    "legend",
                    "legend.key",
                    "legend.frame",
                    "panel",
                } and len(coords) in {8, 16}:
                    corners = tuple(zip(coords[8::2], coords[9::2], strict=True))
                    guides.append(
                        _Guide(
                            role,
                            unquote(text),
                            coords[:4],
                            coords[4:8],
                            len(guides),
                            corners=corners,
                            category=category and _named_tick(unquote(text)),
                        )
                    )
                elif not role.startswith("axis.") and len(coords) == 4:
                    titles.append((role, unquote(text), coords))
                    guides.append(_Guide("title", unquote(text), coords, coords, len(guides)))
                else:
                    raise ValueError("incomplete layout bounds")
            row = _with_axis_labels(_measure_bounds(titles), labels, coverage == "complete")
            _guide_findings(row, guides)
            records.append({**row, "path": unquote(path), "sha256": digest})
        except (IndexError, OSError, ValueError):
            # An interrupted or unsupported export supplies no positive evidence.
            continue
    return records


def _watch_drawn_artists():
    from matplotlib.patches import FancyBboxPatch, Rectangle
    from matplotlib.text import Text

    observed = ContextVar("export_draw_order", default=None)
    sequence = itertools.count()

    def watch(original):
        @wraps(original)
        def draw(artist, renderer, *args, **kwargs):
            result = original(artist, renderer, *args, **kwargs)
            drawn = observed.get()
            if drawn is not None and artist.get_visible():
                drawn[artist] = next(sequence)
            return result

        return draw

    for cls in (Text, FancyBboxPatch, Rectangle):
        cls.draw = watch(cls.draw)
    return observed


def _missing_cjk(drawn: Iterable[object]) -> list[str]:
    """Check visible text at export, even if tight_layout cached all warnings."""
    from matplotlib import font_manager
    from matplotlib.colors import to_rgba
    from matplotlib.text import Text

    coverage = {}
    missing: set[str] = set()
    for artist in drawn:
        if not isinstance(artist, Text) or artist.get_usetex():
            continue
        text = artist.get_text()
        chars = set(re.findall(r"[㐀-鿿豈-﫿]", text))
        if not chars or not to_rgba(artist.get_color(), artist.get_alpha())[3]:
            continue
        props = artist.get_fontproperties()
        if props not in coverage:
            # Matplotlib resolves a generic sans-serif family to one face.
            # An explicit list of families can provide multiple fallback faces.
            resolve = getattr(font_manager.fontManager, "_find_fonts_by_props", None)
            if resolve is None and len(props.get_family()) > 1:
                continue
            paths = resolve(props) if resolve else [font_manager.findfont(props)]
            coverage[props] = [font_manager.get_font(path) for path in paths]
        faces = coverage[props]
        if faces:
            missing.update(c for c in chars if not any(f.get_char_index(ord(c)) for f in faces))
    return sorted(missing)[:16]


def _observe_exports(module, root, records):
    canvas_type = module.FigureCanvasBase
    original = canvas_type.print_figure
    draw_order = None

    @wraps(original)
    def print_figure(canvas, filename, *args, **kwargs):
        nonlocal draw_order
        path = None
        if not isinstance(filename, io.BytesIO):
            name = getattr(filename, "name", None) if hasattr(filename, "write") else filename
            if not isinstance(name, (str, os.PathLike)):
                return original(canvas, filename, *args, **kwargs)
            path = Path(name).resolve()
            if not path.is_relative_to(root):
                return original(canvas, filename, *args, **kwargs)
            if not hasattr(filename, "write") and not path.suffix and not kwargs.get("format"):
                path = path.with_name(path.name.rstrip(".") + "." + canvas.get_default_filetype())
        measured = {"status": "unavailable"}
        if draw_order is None:
            draw_order = _watch_drawn_artists()
        drawn = {}

        def record_draw(event):
            nonlocal measured
            try:
                measured = measure_layout(canvas.figure, event.renderer, drawn)
                try:
                    missing = _missing_cjk(drawn)
                except Exception:
                    # Optional font APIs vary by backend and Matplotlib version.
                    missing = []
                if missing:
                    measured["missing_glyphs"] = missing
                    if measured["status"] in {"checked", "unavailable"}:
                        measured["status"] = "missing_glyphs"
            except Exception:
                # The backend might not expose measurable text. Preserve the export.
                measured = {"status": "unavailable"}
            finally:
                drawn.clear()

        connection = canvas.mpl_connect("draw_event", record_draw)
        token = draw_order.set(drawn)
        try:
            result = original(canvas, filename, *args, **kwargs)
        finally:
            draw_order.reset(token)
            canvas.mpl_disconnect(connection)
        relative = path.relative_to(root).as_posix() if path is not None else ""
        try:
            if path is None:
                digest = hashlib.sha256(filename.getbuffer()).hexdigest()
            else:
                if isinstance(filename, io.BufferedIOBase):
                    filename.flush()
                digest = _digest(path)
            # Keep proof of visible collisions even after an identical redraw
            # with untyped text. The latest export determines the intended axes.
            key = relative, digest, measured["status"], bool(measured.get("overlaps"))
            records.pop(key, None)
            records[key] = {"path": relative, **measured, "sha256": digest}
        except (OSError, ValueError):
            if relative:
                records[relative] = {"path": relative, "status": "unavailable"}
        return result

    canvas_type.print_figure = print_figure


def _run(script, receipt):
    root = Path.cwd().resolve()
    records = {}

    # Leave Matplotlib optional. The program chooses its own backend, rcParams and
    # import order. Install the observer when the ordinary import actually happens.
    class WatchBackend:
        def find_spec(self, fullname, path, target=None):
            if fullname != "matplotlib.backend_bases":
                return None
            sys.meta_path.remove(self)
            spec = PathFinder.find_spec(fullname, path, target)
            if spec is None or not hasattr(spec.loader, "exec_module"):
                return spec
            self.loader = spec.loader
            spec.loader = self
            return spec

        def create_module(self, spec):
            return self.loader.create_module(spec)

        def exec_module(self, module):
            module.__loader__ = module.__spec__.loader = self.loader
            self.loader.exec_module(module)
            _observe_exports(module, root, records)

    sys.meta_path.insert(0, WatchBackend())
    sys.argv[:] = [script]
    try:
        runpy.run_path(script, run_name="__main__")
    finally:
        payload = json.dumps(list(records.values()), ensure_ascii=True)
        Path(receipt).write_text(payload, encoding="utf-8")


if __name__ == "__main__":
    _run(*sys.argv[1:])
