# locator_map.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A locator map of a reportage, drawn as vectors (for the PDFs).

Where the photos were taken (numbered as in the PDF), the GPS track, the
main towns, the borders, coasts, lakes and rivers, a scale, and an inset
placing the area in its region: sober, as in a newspaper, sharp at any
size, made without network.

The countries, lakes and rivers are Natural Earth's (public domain),
downloaded once from its repository into the folder of the AI models
(where the reporter keeps what Carnet downloads); the towns come from
GeoNames, in the same folder (see `geonames`). Drawn with Cairo and
Pango; this module does not import GTK.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import cairo
import gi

gi.require_version('Pango', '1.0')
gi.require_version('PangoCairo', '1.0')
from gi.repository import Pango, PangoCairo  # noqa: E402

from . import geonames  # noqa: E402

FOLDER = 'naturalearth'
SOURCE = ('https://raw.githubusercontent.com/nvkelso/natural-earth-vector/'
          'master/geojson/')
FILES = {
    'countries': ('ne_10m_admin_0_countries.geojson', 13_287_234),
    'lakes': ('ne_50m_lakes.geojson', 876_018),
    'rivers': ('ne_50m_rivers_lake_centerlines.geojson', 827_318),
}
SIZE = sum(size for _name, size in FILES.values())
USER_AGENT = 'Carnet (reportage notebook)'
ATTRIBUTION = 'Natural Earth · GeoNames'

SEA = (0.85, 0.90, 0.93)
LAND = (0.965, 0.955, 0.935)
HOME = (0.93, 0.905, 0.86)           # the countries of the reportage
BORDER = (0.55, 0.53, 0.50)
WATER_LINE = (0.55, 0.70, 0.82)
INK = (0.12, 0.12, 0.12)
TRACK = (0.78, 0.27, 0.0)
MIN_SPAN = 0.6                       # degrees shown, at least
TOWNS = 10


class MapDataError(Exception):
    pass


@dataclass
class Content:
    """What a map shows."""

    points: list[tuple[float, float, int]] = field(default_factory=list)
    tracks: list[list[tuple[float, float]]] = field(default_factory=list)


def folder_of(models_folder: Path) -> Path:
    return Path(models_folder) / FOLDER


def available(models_folder: Path) -> bool:
    return all((folder_of(models_folder) / name).is_file()
               for name, _size in FILES.values())


def download(models_folder: Path,
             progress: Callable[[int, int], None] = lambda _d, _t: None,
             cancel: threading.Event | None = None) -> None:
    """Natural Earth's files, each whole or not at all."""
    folder = folder_of(models_folder)
    folder.mkdir(parents=True, exist_ok=True)
    done = 0
    for name, _size in FILES.values():
        target = folder / name
        if target.is_file():
            done += target.stat().st_size
            continue
        partial = folder / f'.{name}.part'
        request = urllib.request.Request(SOURCE + name,
                                         headers={'User-Agent': USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=60) as response, \
                    open(partial, 'wb') as out:
                while chunk := response.read(1024 * 1024):
                    if cancel is not None and cancel.is_set():
                        raise MapDataError('stopped')
                    out.write(chunk)
                    done += len(chunk)
                    progress(done, SIZE)
            json.loads(partial.read_bytes())
            os.replace(partial, target)
        except urllib.error.URLError as error:
            partial.unlink(missing_ok=True)
            raise MapDataError(geonames.network_error(
                error, SOURCE + name)) from error
        except (OSError, ValueError) as error:
            partial.unlink(missing_ok=True)
            raise MapDataError(f'{name}: {error}') from error
        except BaseException:
            partial.unlink(missing_ok=True)
            raise


# -- the data -----------------------------------------------------------------

@dataclass
class _Shape:
    name: str
    code: str
    rings: list[list[tuple[float, float]]]
    box: tuple[float, float, float, float]
    label: tuple[float, float] | None = None


def _rings(geometry: dict) -> list[list[tuple[float, float]]]:
    kind = geometry.get('type')
    coordinates = geometry.get('coordinates') or []
    if kind == 'Polygon':
        return [[(p[0], p[1]) for p in ring] for ring in coordinates]
    if kind == 'MultiPolygon':
        return [[(p[0], p[1]) for p in ring]
                for polygon in coordinates for ring in polygon]
    if kind == 'LineString':
        return [[(p[0], p[1]) for p in coordinates]]
    if kind == 'MultiLineString':
        return [[(p[0], p[1]) for p in line] for line in coordinates]
    return []


def _box(rings) -> tuple[float, float, float, float]:
    xs = [p[0] for ring in rings for p in ring]
    ys = [p[1] for ring in rings for p in ring]
    return min(xs), min(ys), max(xs), max(ys)


def _read(path: Path) -> list[_Shape]:
    shapes = []
    for feature in json.loads(path.read_text()).get('features') or []:
        rings = _rings(feature.get('geometry') or {})
        if not rings:
            continue
        props = feature.get('properties') or {}
        label = None
        if props.get('LABEL_X') is not None:
            label = (float(props['LABEL_X']), float(props['LABEL_Y']))
        shapes.append(_Shape(str(props.get('NAME') or props.get('name')
                                 or ''),
                             str(props.get('ISO_A2_EH') or
                                 props.get('ISO_A2') or ''),
                             rings, _box(rings), label))
    return shapes


_WORLDS: dict[Path, dict[str, list[_Shape]]] = {}


def world(models_folder: Path) -> dict[str, list[_Shape]]:
    """Natural Earth's shapes, read once."""
    folder = folder_of(models_folder)
    if folder not in _WORLDS:
        if not available(models_folder):
            raise MapDataError('the map data is not downloaded')
        _WORLDS[folder] = {key: _read(folder / name)
                           for key, (name, _s) in FILES.items()}
    return _WORLDS[folder]


def towns(models_folder: Path, box: tuple[float, float, float, float],
          limit: int = TOWNS) -> list[tuple[float, float, str]]:
    """The largest places of GeoNames inside a box (lon, lat, name)."""
    path = geonames.path_of(models_folder)
    if not path.is_file():
        return []
    db = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    try:
        rows = db.execute(
            'SELECT lon, lat, name FROM places WHERE lat BETWEEN ? AND ? '
            'AND lon BETWEEN ? AND ? ORDER BY population DESC LIMIT ?',
            (box[1], box[3], box[0], box[2], limit * 4)).fetchall()
    finally:
        db.close()
    return [(lon, lat, name) for lon, lat, name in rows]


# -- where and how big --------------------------------------------------------

def area(content: Content, width: float, height: float,
         margin: float = 0.18) -> tuple[float, float, float, float]:
    """The box shown: everything with a margin, at least MIN_SPAN wide,
    shaped like the frame."""
    points = [(lon, lat) for lon, lat, _n in content.points] + \
        [p for track in content.tracks for p in track]
    if not points:
        raise MapDataError('nothing located')
    west = min(p[0] for p in points)
    east = max(p[0] for p in points)
    south = min(p[1] for p in points)
    north = max(p[1] for p in points)
    middle = (south + north) / 2
    squeeze = max(0.2, math.cos(math.radians(middle)))
    span_x = max((east - west) * (1 + 2 * margin), MIN_SPAN) * squeeze
    span_y = max((north - south) * (1 + 2 * margin), MIN_SPAN)
    if span_x / span_y < width / height:
        span_x = span_y * width / height
    else:
        span_y = span_x * height / width
    centre_x, centre_y = (west + east) / 2, middle
    half_x = span_x / squeeze / 2
    return (centre_x - half_x, centre_y - span_y / 2,
            centre_x + half_x, centre_y + span_y / 2)


class _Frame:
    """From degrees to the page."""

    def __init__(self, box, x: float, y: float, width: float,
                 height: float):
        self.box = box
        self.x, self.y = x, y
        self.width, self.height = width, height
        self.kx = width / (box[2] - box[0])
        self.ky = height / (box[3] - box[1])

    def __call__(self, lon: float, lat: float) -> tuple[float, float]:
        return (self.x + (lon - self.box[0]) * self.kx,
                self.y + (self.box[3] - lat) * self.ky)

    def inside(self, lon: float, lat: float) -> bool:
        return self.box[0] <= lon <= self.box[2] and \
            self.box[1] <= lat <= self.box[3]

    def km_per_point(self) -> float:
        middle = (self.box[1] + self.box[3]) / 2
        return 111.32 * math.cos(math.radians(middle)) / self.kx


def _overlaps(a, b) -> bool:
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


def _clip(points: list[tuple[float, float]],
          rect: tuple[float, float, float, float]):
    """A polygon cut to a rectangle (Sutherland–Hodgman): what is far
    outside the frame is not written into the PDF."""
    def cut(points, inside, cross):
        out = []
        for i, current in enumerate(points):
            previous = points[i - 1]
            if inside(current):
                if not inside(previous):
                    out.append(cross(previous, current))
                out.append(current)
            elif inside(previous):
                out.append(cross(previous, current))
        return out

    def at_x(edge):
        return lambda a, b: (edge, a[1] + (b[1] - a[1]) * (edge - a[0])
                             / (b[0] - a[0]))

    def at_y(edge):
        return lambda a, b: (a[0] + (b[0] - a[0]) * (edge - a[1])
                             / (b[1] - a[1]), edge)

    left, top, right, bottom = rect
    for inside, cross in ((lambda p: p[0] >= left, at_x(left)),
                          (lambda p: p[0] <= right, at_x(right)),
                          (lambda p: p[1] >= top, at_y(top)),
                          (lambda p: p[1] <= bottom, at_y(bottom))):
        if not points:
            break
        points = cut(points, inside, cross)
    return points


def _path(cr: cairo.Context, frame: _Frame, ring, close: bool) -> None:
    """A ring (closed) or a line, cut to the frame and without the
    points closer than a third of a point to the previous one."""
    pad = 6.0
    rect = (frame.x - pad, frame.y - pad, frame.x + frame.width + pad,
            frame.y + frame.height + pad)
    points = [frame(lon, lat) for lon, lat in ring]
    if close:
        points = _clip(points, rect)
        pieces = [points] if len(points) > 2 else []
    else:
        pieces, piece = [], []
        for a, b in zip(points, points[1:]):
            if _overlaps((min(a[0], b[0]), min(a[1], b[1]),
                          max(a[0], b[0]), max(a[1], b[1])), rect):
                if not piece:
                    piece.append(a)
                piece.append(b)
            elif piece:
                pieces.append(piece)
                piece = []
        if piece:
            pieces.append(piece)
    for piece in pieces:
        last = piece[0]
        cr.move_to(*last)
        for point in piece[1:]:
            if abs(point[0] - last[0]) + abs(point[1] - last[1]) >= 0.35:
                cr.line_to(*point)
                last = point
        if close:
            cr.close_path()


def _label(cr: cairo.Context, text: str, size: float, bold: bool = False,
           letters: float = 0.0) -> Pango.Layout:
    layout = PangoCairo.create_layout(cr)
    font = Pango.FontDescription.from_string(f'Sans {size}')
    if bold:
        font.set_weight(Pango.Weight.BOLD)
    layout.set_font_description(font)
    if letters:
        attributes = Pango.AttrList()
        attributes.insert(Pango.attr_letter_spacing_new(
            int(letters * Pango.SCALE)))
        layout.set_attributes(attributes)
    layout.set_text(text, -1)
    return layout


def _halo_text(cr: cairo.Context, layout: Pango.Layout, x: float, y: float,
               color=INK) -> None:
    cr.move_to(x, y)
    PangoCairo.layout_path(cr, layout)
    cr.set_source_rgba(1, 1, 1, 0.85)
    cr.set_line_width(2.5)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    cr.stroke()
    cr.set_source_rgb(*color)
    cr.move_to(x, y)
    PangoCairo.show_layout(cr, layout)
    cr.new_path()


def _land(cr: cairo.Context, frame: _Frame, data, home: set[str],
          line: float) -> None:
    box = frame.box
    shown = [s for s in data['countries'] if _overlaps(s.box, box)]
    cr.set_source_rgb(*SEA)
    cr.rectangle(frame.x, frame.y, frame.width, frame.height)
    cr.fill()
    cr.set_fill_rule(cairo.FILL_RULE_EVEN_ODD)
    for shape in shown:
        for ring in shape.rings:
            _path(cr, frame, ring, True)
        cr.set_source_rgb(*(HOME if shape.code in home else LAND))
        cr.fill()
    for shape in data['lakes']:
        if _overlaps(shape.box, box):
            for ring in shape.rings:
                _path(cr, frame, ring, True)
            cr.set_source_rgb(*SEA)
            cr.fill()
    cr.set_line_width(line * 0.7)
    cr.set_source_rgb(*WATER_LINE)
    for shape in data['rivers']:
        if _overlaps(shape.box, box):
            for ring in shape.rings:
                _path(cr, frame, ring, False)
            cr.stroke()
    cr.set_line_width(line)
    cr.set_source_rgb(*BORDER)
    for shape in shown:
        for ring in shape.rings:
            _path(cr, frame, ring, True)
        cr.stroke()


def _country_names(cr: cairo.Context, frame: _Frame, data,
                   taken: list) -> None:
    """The countries' names, where nothing else is written."""
    for shape in data['countries']:
        if not shape.label or not frame.inside(*shape.label) or \
                not _overlaps(shape.box, frame.box):
            continue
        layout = _label(cr, shape.name.upper(), 7.5, letters=2.0)
        extents = layout.get_pixel_extents()[1]
        x, y = frame(*shape.label)
        rect = (x - extents.width / 2, y - extents.height / 2,
                x + extents.width / 2, y + extents.height / 2)
        if any(_overlaps(rect, other) for other in taken):
            continue
        taken.append(rect)
        cr.new_path()
        cr.set_source_rgb(0.55, 0.50, 0.45)
        cr.move_to(rect[0], rect[1])
        PangoCairo.show_layout(cr, layout)
        cr.new_path()


def _groups(points, frame: _Frame, radius: float):
    """Points closer than `radius` share one mark (their numbers)."""
    groups: list[list] = []
    for lon, lat, number in sorted(points, key=lambda p: p[2]):
        x, y = frame(lon, lat)
        for group in groups:
            if math.hypot(group[0] - x, group[1] - y) < radius:
                group[2].append(number)
                break
        else:
            groups.append([x, y, [number]])
    return groups


def _numbers(numbers: list[int]) -> str:
    numbers = sorted(set(numbers))
    if len(numbers) > 2 and numbers[-1] - numbers[0] == len(numbers) - 1:
        return f'{numbers[0]}–{numbers[-1]}'
    return ', '.join(str(n) for n in numbers[:4]) + \
        ('…' if len(numbers) > 4 else '')


def _scale(cr: cairo.Context, frame: _Frame) -> None:
    km = frame.km_per_point() * frame.width * 0.2
    nice = next((n for n in (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000,
                             2000) if n >= km * 0.6), 2000)
    length = nice / frame.km_per_point()
    x = frame.x + 12
    y = frame.y + frame.height - 14
    cr.set_source_rgb(*INK)
    cr.set_line_width(1.2)
    cr.move_to(x, y - 3)
    cr.line_to(x, y)
    cr.line_to(x + length, y)
    cr.line_to(x + length, y - 3)
    cr.stroke()
    _halo_text(cr, _label(cr, f'{nice} km', 6.5), x + length + 4, y - 6)


def draw(cr: cairo.Context, x: float, y: float, width: float,
         height: float, content: Content, models_folder: Path,
         inset: bool = True) -> None:
    """The map in a frame of the page (raises MapDataError)."""
    data = world(models_folder)
    box = area(content, width, height)
    frame = _Frame(box, x, y, width, height)
    located = [(lon, lat) for lon, lat, _n in content.points] + \
        [p for track in content.tracks for p in track]
    home = {s.code for s in data['countries'] for lon, lat in located[:50]
            if s.box[0] <= lon <= s.box[2] and s.box[1] <= lat <= s.box[3]}
    cr.save()
    cr.rectangle(x, y, width, height)
    cr.clip()
    _land(cr, frame, data, home, 0.6)
    marks = []
    for gx, gy, numbers in _groups(content.points, frame, 14):
        layout = _label(cr, _numbers(numbers), 6.5, bold=True)
        extents = layout.get_pixel_extents()[1]
        half = max(7.0, extents.width / 2 + 3.5)
        marks.append((gx, gy, half, layout, extents))
    taken = [(gx - half - 1, gy - 8, gx + half + 1, gy + 8)
             for gx, gy, half, _l, _e in marks]
    # Towns, the biggest first, never over one another nor a mark.
    shown = 0
    dots: list[tuple[float, float]] = []
    for lon, lat, name in towns(models_folder, box):
        if shown >= TOWNS:
            break
        px, py = frame(lon, lat)
        if any(math.hypot(px - ox, py - oy) < 36 for ox, oy in dots):
            continue                # a suburb of a town already named
        layout = _label(cr, name, 7)
        extents = layout.get_pixel_extents()[1]
        w, h = extents.width, extents.height
        # A town under a mark keeps its name, beside the mark.
        under = next((half for gx, gy, half, _l, _e in marks
                      if abs(gx - px) <= half and abs(gy - py) <= 7), None)
        gap = under + 3 if under is not None else 4
        spot = None
        for tx, ty in ((px + gap, py - h / 2), (px - gap - w, py - h / 2),
                       (px - w / 2, py - h - (10 if under else 3)),
                       (px - w / 2, py + (10 if under else 3))):
            rect = (tx - 1, ty - 1, tx + w + 1, ty + h + 1)
            if rect[0] < x + 2 or rect[2] > x + width - 2 or \
                    rect[1] < y + 2 or rect[3] > y + height - 2:
                continue
            if not any(_overlaps(rect, other) for other in taken):
                spot = (tx, ty, rect)
                break
        if spot is None:
            continue
        taken.append(spot[2])
        if under is None:
            taken.append((px - 2, py - 2, px + 2, py + 2))
            cr.new_path()
            cr.set_source_rgb(*INK)
            cr.arc(px, py, 1.6, 0, 2 * math.pi)
            cr.fill()
        shown += 1
        dots.append((px, py))
        _halo_text(cr, layout, spot[0], spot[1])
    _country_names(cr, frame, data, taken)
    # The track, then the photos.
    cr.set_source_rgb(*TRACK)
    cr.set_line_width(1.3)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    for track in content.tracks:
        _path(cr, frame, track, False)
        cr.stroke()
    for gx, gy, half, layout, extents in marks:
        cr.new_path()
        cr.set_source_rgb(*INK)
        cr.new_sub_path()
        cr.arc(gx - half + 7, gy, 7, math.pi / 2, 3 * math.pi / 2)
        cr.arc(gx + half - 7, gy, 7, -math.pi / 2, math.pi / 2)
        cr.close_path()
        cr.fill_preserve()
        cr.set_source_rgb(1, 1, 1)
        cr.set_line_width(1)
        cr.stroke()
        cr.move_to(gx - extents.width / 2, gy - extents.height / 2)
        PangoCairo.show_layout(cr, layout)
        cr.new_path()
    _scale(cr, frame)
    attribution = _label(cr, ATTRIBUTION, 5.5)
    extents = attribution.get_pixel_extents()[1]
    _halo_text(cr, attribution, x + width - extents.width - 6,
               y + height - extents.height - 4, (0.4, 0.4, 0.4))
    if inset:
        _inset(cr, frame, data, home,
               [frame(lon, lat) for lon, lat in located])
    cr.restore()
    cr.set_source_rgb(*BORDER)
    cr.set_line_width(0.6)
    cr.rectangle(x, y, width, height)
    cr.stroke()


def _inset(cr: cairo.Context, frame: _Frame, data, home,
           marks: list[tuple[float, float]]) -> None:
    """The area in its region, in the corner that hides the fewest
    photos, pins or points of the track (the top right one if it can)."""
    side = min(frame.width, frame.height) * 0.3
    right = frame.x + frame.width - side - 8
    low = frame.y + frame.height - side - 26    # above the scale
    corners = ((right, frame.y + 8), (frame.x + 8, frame.y + 8),
               (right, low), (frame.x + 8, low))

    def hidden(corner) -> int:
        cx, cy = corner
        return sum(1 for mx, my in marks
                   if cx - 10 <= mx <= cx + side + 10
                   and cy - 10 <= my <= cy + side + 10)

    x, y = min(corners, key=hidden)
    box = frame.box
    centre_x, centre_y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    span = max(14.0, (box[2] - box[0]) * 6)
    squeeze = max(0.2, math.cos(math.radians(centre_y)))
    wide = (centre_x - span / 2 / squeeze, centre_y - span / 2,
            centre_x + span / 2 / squeeze, centre_y + span / 2)
    small = _Frame(wide, x, y, side, side)
    cr.save()
    cr.rectangle(x, y, side, side)
    cr.clip()
    _land(cr, small, data, home, 0.35)
    left, top = small(box[0], box[3])
    right, bottom = small(box[2], box[1])
    cr.set_source_rgb(*TRACK)
    cr.set_line_width(1.2)
    cr.rectangle(left, top, max(2.0, right - left), max(2.0, bottom - top))
    cr.stroke()
    cr.restore()
    cr.set_source_rgb(1, 1, 1)
    cr.set_line_width(2)
    cr.rectangle(x, y, side, side)
    cr.stroke()
    cr.set_source_rgb(*BORDER)
    cr.set_line_width(0.5)
    cr.rectangle(x - 1, y - 1, side + 2, side + 2)
    cr.stroke()
