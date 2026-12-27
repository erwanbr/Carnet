# wall_paper.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What the photos and the papers of the wall look like, all of them held
by a piece of clear tape.

A photo already developed is a print: a white margin and the black border
left by the edge of a negative. One that is still to be developed is a
piece of film, so that what is left to retouch is seen at a glance; those
that follow each other are one strip (see `wall.strips`).

Sizes are at the normal scale of the wall; `scale` is how near it is seen.
"""

from __future__ import annotations

from math import radians
from random import Random

import cairo
from gi.repository import Graphene, Gtk, Pango

from .widgets import anonymity_mark, veil, veil_mark

# Around the picture: left, top, right, bottom.
Edges = tuple[int, int, int, int]
MARGINS: Edges = (12, 12, 12, 19)       # a print
FILM: Edges = (3, 12, 3, 20)
FILM_UPRIGHT: Edges = (20, 8, 12, 8)    # the film turned, for a portrait

TAPE_WIDTH, TAPE_HEIGHT, TAPE_ABOVE = 46, 19, 8
PITCH = 10                              # from a perforation to the next
HOLE = (5, 6)
BLACK = (0.051, 0.043, 0.035)
HOLES = (0.373, 0.361, 0.333)


def edges(developed: bool, ratio: float) -> Edges:
    """`ratio`: height over width of the picture."""
    if developed:
        return MARGINS
    return FILM_UPRIGHT if ratio > 1 else FILM


def height(around: Edges, width: float, ratio: float) -> float:
    """Of the whole paper, from its width."""
    left, top, right, bottom = around
    return max(1, width - left - right) * ratio + top + bottom


def width(around: Edges, tall: float, ratio: float) -> float:
    """Of the whole paper, from its height."""
    left, top, right, bottom = around
    return max(1, tall - top - bottom) / ratio + left + right


def _area(box: Graphene.Rect, beyond: float) -> Graphene.Rect:
    return Graphene.Rect().init(
        box.get_x() - beyond, box.get_y() - beyond,
        box.get_width() + 2 * beyond, box.get_height() + 2 * beyond)


def _stick(widget: Gtk.Widget, snapshot: Gtk.Snapshot, scale: float,
           places, seed: str) -> None:
    """Pieces of tape astride the top; `places`: their middles, from 0
    (left) to 1."""
    # Its edges: they are around what it holds, its padding included.
    found, box = widget.compute_bounds(widget)
    if not places or not found:
        return
    chance = Random(seed)
    cr = snapshot.append_cairo(_area(box, 2 * TAPE_HEIGHT * scale))
    for place in places:
        cr.save()
        cr.translate(box.get_x() + box.get_width() * place, box.get_y())
        cr.scale(scale, scale)
        cr.translate(0, TAPE_HEIGHT / 2 - TAPE_ABOVE)
        cr.rotate(radians(chance.uniform(-2, 2)))
        x, y = -TAPE_WIDTH / 2, -TAPE_HEIGHT / 2
        cr.set_source_rgba(0, 0, 0, 0.14)
        cr.rectangle(x, y + 1, TAPE_WIDTH, TAPE_HEIGHT)
        cr.fill()
        clear = cairo.LinearGradient(0, y, 0, -y)
        clear.add_color_stop_rgba(0, 1, 1, 1, 0.26)
        clear.add_color_stop_rgba(1, 1, 1, 1, 0.17)
        cr.set_source(clear)
        cr.rectangle(x, y, TAPE_WIDTH, TAPE_HEIGHT)
        cr.fill()
        cr.set_source_rgba(1, 1, 1, 0.22)
        for side in (x, -x - 1):
            cr.rectangle(side, y, 1, TAPE_HEIGHT)
        cr.fill()
        cr.restore()


class TapedPaper(Gtk.Box):
    """A sentence, or a slip."""

    def __init__(self, scale: float, seed: str, **props):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **props)
        self._scale = scale
        self._seed = seed

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        Gtk.Box.do_snapshot(self, snapshot)
        _stick(self, snapshot, self._scale, (0.5,), self._seed)


class TapedPhoto(Gtk.Overlay):
    """A photo of the wall, print or film. In a strip, `start` is how far
    along it this frame begins, `first` and `last` whether it ends it."""

    def __init__(self, paintable, around: Edges, scale: float, number: int,
                 seed: str, strip: bool = False, start: float = 0,
                 first: bool = True, last: bool = True):
        super().__init__(css_classes=[
            'wall-print' if around == MARGINS else 'wall-film'])
        if strip:
            self.add_css_class('in-strip')
        self.around = around
        self._scale = scale
        self._number = f'{number:02d}'
        self._seed = seed
        self._start = start
        self._ends = first, last
        if strip:
            self._tapes = ((0.3,) if first else ()) + \
                ((0.7,) if last else ())
        else:
            self._tapes = (0.5,)
        left, top, right, bottom = [round(edge * scale) for edge in around]
        self.picture = Gtk.Picture(
            content_fit=Gtk.ContentFit.COVER, can_shrink=True,
            paintable=paintable, margin_start=left, margin_top=top,
            margin_end=right, margin_bottom=bottom,
            overflow=Gtk.Overflow.HIDDEN)
        self.set_child(self.picture)

    def resize(self, wide: float, tall: float) -> None:
        self.set_size_request(round(wide), round(tall))

    def cover(self, hidden: bool) -> None:
        """A veiled photo: blurred, and said so."""
        veil(self.picture, hidden)
        mark = veil_mark()
        mark.set_visible(hidden)
        self.add_overlay(mark)

    def warn(self) -> None:
        """Someone in it asked for anonymity."""
        danger = anonymity_mark()
        danger.set_valign(Gtk.Align.END)
        danger.set_margin_start(self.picture.get_margin_start() + 4)
        danger.set_margin_bottom(self.picture.get_margin_bottom() + 4)
        danger.set_visible(True)
        self.add_overlay(danger)

    def flag(self, words: str) -> None:
        self.add_overlay(Gtk.Label(
            label=words, halign=Gtk.Align.END, valign=Gtk.Align.START,
            margin_top=self.picture.get_margin_top() + 4,
            margin_end=self.picture.get_margin_end() + 4,
            ellipsize=Pango.EllipsizeMode.END, css_classes=['wall-doubt']))

    # -- drawing ----------------------------------------------------------

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        cr = snapshot.append_cairo(Graphene.Rect().init(
            0, 0, self.get_width(), self.get_height()))
        cr.scale(self._scale, self._scale)
        wide = self.get_width() / self._scale
        tall = self.get_height() / self._scale
        if self.around == MARGINS:
            self._draw_border(cr, wide, tall)
        elif self.around == FILM:
            self._draw_film(cr, wide, tall)
        else:                           # the same film, a quarter turned
            cr.translate(wide, 0)
            cr.rotate(radians(90))
            self._draw_film(cr, tall, wide)
        del cr
        Gtk.Overlay.do_snapshot(self, snapshot)
        self._write_number(snapshot)
        _stick(self, snapshot, self._scale, self._tapes, self._seed)

    def _draw_border(self, cr, wide: float, tall: float) -> None:
        """The black around the picture, uneven as with a negative carrier
        filed by hand; always the same for a photo."""
        chance = Random(self._seed)
        left, top, right, bottom = self.around
        sides = [chance.uniform(2, 3.5) for _side in range(4)]
        x, y = left - sides[0], top - sides[1]
        far, low = wide - right + sides[2], tall - bottom + sides[3]

        def along(start: float, end: float) -> list[float]:
            places, at, way = [], start, 1 if end > start else -1
            while (end - at) * way > 1:
                places.append(at)
                at += way * chance.uniform(3, 7)
            return places

        def uneven() -> float:
            slip = chance.uniform(-0.4, 0.9) if chance.random() > 0.95 else 0
            return chance.uniform(-0.38, 0.38) + slip
        points = [(p, y + uneven()) for p in along(x + 2, far - 1)]
        points += [(far + uneven(), p) for p in along(y + 2, low - 1)]
        points += [(p, low + uneven()) for p in along(far - 2, x + 1)]
        points += [(x + uneven(), p) for p in along(low - 2, y + 1)]
        if len(points) < 3:
            return
        ends = [((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
                for a, b in zip(points, points[1:] + points[:1])]
        cr.move_to(*ends[-1])
        here = ends[-1]
        for corner, end in zip(points, ends):
            cr.curve_to(*[(a + 2 * c) / 3 for a, c in zip(here, corner)],
                        *[(b + 2 * c) / 3 for b, c in zip(end, corner)],
                        *end)
            here = end
        cr.close_path()
        cr.set_source_rgb(0.043, 0.039, 0.035)
        cr.fill()

    def _draw_film(self, cr, long: float, across: float) -> None:
        """Lengthwise, the numbers below."""
        cr.set_source_rgb(*BLACK)
        cr.rectangle(0, 0, long, across)
        cr.fill()
        cr.set_source_rgba(1, 0.94, 0.84, 0.13)     # the light on its edge
        cr.rectangle(0, 0, long, 0.8)
        cr.rectangle(0, across - 0.8, long, 0.8)
        first, last = self._ends
        if first:
            cr.rectangle(0, 0.8, 0.8, across - 1.6)
        if last:
            cr.rectangle(long - 0.8, 0.8, 0.8, across - 1.6)
        cr.fill()
        # The perforations go on from a frame of a strip to the next.
        cr.rectangle(0, 0, long, across)
        cr.clip()
        cr.set_source_rgb(*HOLES)
        at = (PITCH - HOLE[0]) / 2 - self._start % PITCH
        while at < long:
            whole = (at >= 1 or not first) and \
                (at + HOLE[0] <= long - 1 or not last)
            for y in (3.5, across - 17.5):
                if whole:
                    _rounded(cr, at, y, *HOLE, 1.4)
            at += PITCH
        cr.fill()

    def _write_number(self, snapshot: Gtk.Snapshot) -> None:
        layout = self.create_pango_layout(self._number)
        font = self.get_pango_context().get_font_description().copy()
        font.set_weight(Pango.Weight.SEMIBOLD)
        font.set_absolute_size(10 * self._scale * Pango.SCALE)
        layout.set_font_description(font)
        tall = layout.get_pixel_size()[1]
        scale = self._scale
        place = Graphene.Point()
        snapshot.save()
        if self.around == FILM_UPRIGHT:
            snapshot.translate(place.init(1 * scale + tall, 12 * scale))
            snapshot.rotate(90)
        elif self.around == FILM:
            snapshot.translate(place.init(
                8 * scale, self.get_height() - tall + 0.5 * scale))
        else:
            snapshot.translate(place.init(
                12 * scale, self.get_height() - tall - 1.5 * scale))
        snapshot.append_layout(layout, self.get_color())
        snapshot.restore()


def _rounded(cr, x: float, y: float, wide: float, tall: float,
             radius: float) -> None:
    cr.new_sub_path()
    for turn, across, down in ((-90, x + wide - radius, y + radius),
                               (0, x + wide - radius, y + tall - radius),
                               (90, x + radius, y + tall - radius),
                               (180, x + radius, y + radius)):
        cr.arc(across, down, radius, radians(turn), radians(turn + 90))
    cr.close_path()
