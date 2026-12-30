# derush_widgets.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The strip of Derush: the wave of a video or a sound, that of the
recorder under it, the passages kept, numbered, and the markers. A click
plays from there; the ends of the passages are drawn with the mouse. And
the sentences, that follow what plays."""

from __future__ import annotations

import math
from collections.abc import Callable
from gettext import gettext as _

from gi.repository import Gdk, GLib, Gtk, Pango, PangoCairo

from .media import duration_text
from .panel_widgets import small_picture
from .rushes import COLOURS, SHORTEST, Marker, Said, colour_of, holds
from .sound_check import RATE
from .textutils import fold
from .widgets import clear_box, wrap_box

FLAGS = 18                  # the height of the names of the markers
GAP = 4
EDGE = 9                    # how near an end is taken
# The colours of the markers, readable under white.
PAINT = dict(zip(COLOURS, (
    (0.80, 0.38, 0.0), (0.57, 0.25, 0.67), (0.11, 0.44, 0.85),
    (0.80, 0.24, 0.50), (0.0, 0.52, 0.56), (0.60, 0.46, 0.0))))
GREEN = (0.15, 0.64, 0.41)
ORANGE = (0.90, 0.38, 0.0)      # a passage that has only begun
# What can be removed on the strip: the I without its O, a passage, a marker.
BEGUN, PASSAGE, MARKER = 'begun', 'passage', 'marker'
CROSS = 9                   # the radius of its ×
TAG_KEYS = 9                # the tags given with a figure


def digit_of(keyval: int, code: int) -> int | None:
    """The figure of a key: of the row above the letters also when it
    writes something else without Shift (« é » on a French keyboard), or
    of the numeric pad."""
    for first in (Gdk.KEY_0, Gdk.KEY_KP_0):
        if first <= keyval <= first + 9:
            return keyval - first
    return (code - 9) % 10 if 10 <= code <= 19 else None


def with_key(label: str, key: str, first: bool = False) -> Gtk.Box:
    """What a button does, and its key in small."""
    box = Gtk.Box(spacing=7, halign=Gtk.Align.CENTER)
    if label:
        box.append(Gtk.Label(
            label=label, max_width_chars=24,
            ellipsize=Pango.EllipsizeMode.END if len(label) > 24
            else Pango.EllipsizeMode.NONE))
    if key:
        small = Gtk.Label(label=key, css_classes=['derush-key'])
        (box.prepend if first else box.append)(small)
    return box


class Strip(Gtk.DrawingArea):
    """`seek`: called with the seconds clicked; `trimmed`: with (which
    passage, start, end) once drawn; `whole`: without any passage, the
    ends of the media can be drawn (it is then the passage 0); `removed`:
    with (what, which one) once its × is clicked, shown under the mouse;
    `named`: with (which marker, where) once its name is clicked."""

    __gtype_name__ = 'CarnetRushStrip'

    def __init__(self, lane: int = 30, flags: bool = False,
                 seek: Callable[[float], None] | None = None,
                 trimmed: Callable[[int, float, float], None] | None = None,
                 whole: bool = False,
                 removed: Callable[[str, int], None] | None = None,
                 named: Callable[[int, Gdk.Rectangle], None] | None = None
                 ):
        super().__init__(hexpand=True)
        self._lane, self._flags = lane, flags
        self._seek, self._trimmed, self._whole = seek, trimmed, whole
        self.begun: float | None = None     # an I without its O
        self._lanes: list[tuple[bytes, float]] = []
        self.length = 0.0
        self.passages: list[tuple[float, float]] = []
        self.markers: list[Marker] = []
        self._names: list[str] = []
        self.position: float | None = None
        self._bars: dict[tuple[int, int], list[float]] = {}
        self._held: tuple[int, int] | None = None   # (passage, end) drawn
        self._removed, self._named = removed, named
        self._name: int | None = None       # the marker pressed
        self._over: tuple[str, int] | None = None   # what has its ×
        self._pressed: tuple[str, int] | None = None
        self._labels: dict[int, float] = {}         # how wide each flag is
        self.set_draw_func(self._draw)
        if removed is not None:
            motion = Gtk.EventControllerMotion()
            motion.connect('motion', lambda _c, x, y: self._point(x, y))
            motion.connect('leave', lambda _c: self._point(None, 0))
            self.add_controller(motion)
        if seek is not None:
            drag = Gtk.GestureDrag()
            drag.connect('drag-begin', self._on_begin)
            drag.connect('drag-update', self._on_move)
            drag.connect('drag-end', self._on_end)
            self.add_controller(drag)
            self.set_cursor_from_name('pointer')

    def show_media(self, length: float,
                   lanes: list[tuple[bytes, float]]) -> None:
        """`lanes`: the levels of each recording and when it starts."""
        self.length, self._lanes = max(length, 0.01), lanes or [(b'', 0.0)]
        self._bars = {}
        self.set_content_height(
            (FLAGS if self._flags else 0) + len(self._lanes) * self._lane
            + (len(self._lanes) - 1) * GAP)
        self.queue_draw()

    def show_choice(self, passages: list[tuple[float, float]],
                    markers: list[Marker] = (),
                    names: list[str] = (),
                    begun: float | None = None) -> None:
        self.begun = begun
        self.passages, self.markers = list(passages), list(markers)
        self._names = list(names)
        self._over = None
        self.queue_draw()

    def set_position(self, seconds: float | None) -> None:
        if seconds != self.position:
            self.position = seconds
            self.queue_draw()

    # -- the mouse --------------------------------------------------------

    def _seconds(self, x: float) -> float:
        return max(0.0, min(1.0, x / max(1, self.get_width()))) * self.length

    def _ends(self) -> list[tuple[float, float]]:
        return self.passages or ([(0.0, self.length)] if self._whole
                                 else [])

    def _cross(self, what: tuple[str, int]) -> tuple[float, float]:
        """Where the × of a thing is: in it, or beside when it is small."""
        kind, index = what
        width, top = self.get_width(), FLAGS if self._flags else 0
        scale = width / self.length
        if kind == MARKER:
            x = self.markers[index].at * scale + \
                self._labels.get(index, 2) + CROSS + 1
            return min(x, width - CROSS), CROSS
        if kind == BEGUN:
            x = self.begun * scale + CROSS + 6
            return min(x, width - CROSS), top + CROSS + 3
        start, end = (at * scale for at in self.passages[index])
        if end - start >= 4 * CROSS + 8:
            x = end - EDGE - CROSS - 2      # the end itself can be taken
        elif end + 2 * CROSS + 4 <= width:
            x = end + CROSS + 4
        else:
            x = start - CROSS - 4
        return x, top + CROSS + 3

    def _on_cross(self, x: float, y: float) -> bool:
        if self._over is None:
            return False
        at, height = self._cross(self._over)
        return (x - at) ** 2 + (y - height) ** 2 <= (CROSS + 2) ** 2

    def _under(self, x: float, y: float) -> tuple[str, int] | None:
        scale = self.get_width() / self.length
        if self._flags and y < FLAGS:
            for index in reversed(range(len(self.markers))):
                at = self.markers[index].at * scale
                if at - 5 <= x <= at + max(6, self._labels.get(index, 0)):
                    return MARKER, index
        if self.begun is not None and self.begun * scale - 5 <= x <= max(
                self.begun, self.position or 0) * scale + 5:
            return BEGUN, 0
        return next(((PASSAGE, i) for i, (a, b) in enumerate(self.passages)
                     if a * scale - 4 <= x <= b * scale + 4), None)

    def _point(self, x: float | None, y: float) -> None:
        if self._held is not None or self._pressed is not None:
            return
        if x is None:
            over = None
        elif self._on_cross(x, y):
            return
        else:
            over = self._under(x, y)
        if over != self._over:
            self._over = over
            self.queue_draw()

    def _on_begin(self, _gesture, x: float, y: float) -> None:
        self._held, self._from = None, x
        self._pressed = self._over if self._on_cross(x, y) else None
        if self._pressed is not None:
            return
        under = self._under(x, y) if self._named is not None else None
        self._name = under[1] if under is not None and \
            under[0] == MARKER else None
        if self._name is not None:
            return
        if self._trimmed is not None:
            near = [(abs(end / self.length * self.get_width() - x),
                     index, side)
                    for index, ends in enumerate(self._ends())
                    for side, end in enumerate(ends)]
            if near and min(near)[0] <= EDGE:
                self._held = min(near)[1:]
        if self._held is None:
            self._seek(self._seconds(x))

    def _on_move(self, _gesture, dx: float, _dy: float) -> None:
        if self._pressed is not None or self._name is not None:
            return
        now = self._seconds(self._from + dx)
        if self._held is None:
            if abs(dx) > 4:
                self._seek(now)
            return
        index, side = self._held
        passages = self._ends()
        # Never over the one before nor the one after.
        low = passages[index - 1][1] if index else 0.0
        high = passages[index + 1][0] if index + 1 < len(passages) \
            else self.length
        start, end = passages[index]
        if side == 0:
            start = max(low, min(now, end - SHORTEST))
        else:
            end = min(high, max(now, start + SHORTEST))
        self.passages = [*passages[:index], (start, end),
                         *passages[index + 1:]]
        self.queue_draw()

    def _on_end(self, _gesture, dx: float, dy: float) -> None:
        pressed, self._pressed = self._pressed, None
        if pressed is not None:
            if abs(dx) + abs(dy) <= CROSS:
                self._over = None
                self._removed(*pressed)
            return
        name, self._name = self._name, None
        if name is not None:
            place = Gdk.Rectangle()
            place.x = int(self.markers[name].at * self.get_width()
                          / self.length)
            place.width = int(self._labels.get(name, 2))
            place.height = FLAGS
            self._named(name, place)
            return
        held, self._held = self._held, None
        if held is None:
            return
        if abs(dx) > 1:
            self._trimmed(held[0], *self._ends()[held[0]])
        else:
            self._seek(self._seconds(self._from))

    # -- drawing ----------------------------------------------------------

    def _levels(self, index: int, count: int) -> list[float]:
        """The peaks of a lane over the whole strip, where it is heard."""
        found = self._bars.get((index, count))
        if found is None:
            levels, offset = self._lanes[index]
            peaks = levels[len(levels) // 2:]
            found = []
            for i in range(count):
                since = int((i / count * self.length - offset) * RATE)
                until = int(((i + 1) / count * self.length - offset) * RATE)
                part = peaks[max(0, since):max(0, until, since + 1)] \
                    if until > 0 else b''
                found.append(max(0.0, 1 - min(part) / 2 / 48)
                             if part else 0.0)
            self._bars = {k: v for k, v in self._bars.items()
                          if k[1] == count}
            self._bars[index, count] = found
        return found

    def _draw(self, _area, cr, width: int, height: int) -> None:
        if self.length <= 0 or width <= 0:
            return
        top = FLAGS if self._flags else 0
        style = self.get_color()
        for index in range(len(self._lanes)):
            middle = top + index * (self._lane + GAP) + self._lane / 2
            count = max(1, width // 4)
            for i, level in enumerate(self._levels(index, count)):
                at = (i + 0.5) / count * self.length
                kept = any(a <= at <= b for a, b in self.passages)
                if index:
                    cr.set_source_rgba(0.38, 0.63, 0.92, 1)
                else:
                    cr.set_source_rgba(style.red, style.green, style.blue,
                                       0.75 if kept else 0.38)
                half = max(1.0, level * (self._lane / 2 - 2))
                cr.rectangle(i * width / count, middle - half,
                             max(1.0, width / count - 1.5), 2 * half)
                cr.fill()
        for start, end in self.passages:
            x, wide = start / self.length * width, \
                max(3, (end - start) / self.length * width)
            cr.set_source_rgba(*GREEN, 0.2)
            cr.rectangle(x, top, wide, height - top)
            cr.fill()
            cr.set_source_rgb(*GREEN)
            cr.set_line_width(1.5)
            cr.rectangle(x + 0.75, top + 0.75, max(1.5, wide - 1.5),
                         height - top - 1.5)
            cr.stroke()
        if self._trimmed is not None:
            cr.set_source_rgb(*GREEN)
            for end in (end for ends in self._ends() for end in ends):
                x = min(width - 5, max(0, end / self.length * width - 2.5))
                cr.rectangle(x, top, 5, height - top)
                cr.fill()
        if self.begun is not None:
            x = self.begun / self.length * width
            until = max(self.begun, self.position or 0) / self.length * width
            cr.set_source_rgba(*ORANGE, 0.35)
            cr.rectangle(x, top, until - x, height - top)
            cr.fill()
            cr.set_source_rgb(*ORANGE)
            cr.rectangle(x, top, 4, height - top)
            cr.fill()
        if len(self.passages) > 1:
            self._draw_numbers(cr, width, top)
        self._draw_flags(cr, width, height)
        if self.position is not None:
            cr.set_source_rgba(style.red, style.green, style.blue, 1)
            cr.rectangle(min(self.position / self.length, 1) * width - 1,
                         max(0, top - 4), 2, height)
            cr.fill()
        if self._over is not None:
            self._draw_cross(cr, *self._cross(self._over))

    def _draw_cross(self, cr, x: float, y: float) -> None:
        cr.new_path()
        cr.arc(x, y, CROSS, 0, 2 * math.pi)
        cr.set_source_rgb(0.12, 0.12, 0.12)
        cr.fill_preserve()
        cr.set_source_rgb(1, 1, 1)
        cr.set_line_width(1)
        cr.stroke()
        cr.set_line_width(1.8)
        for side in (-1, 1):
            cr.move_to(x - 3.2, y - 3.2 * side)
            cr.line_to(x + 3.2, y + 3.2 * side)
        cr.stroke()

    def _draw_numbers(self, cr, width: int, top: int) -> None:
        layout = self.create_pango_layout('')
        font = self.get_pango_context().get_font_description().copy()
        font.set_size(round(font.get_size() * 0.75))
        font.set_weight(Pango.Weight.BOLD)
        layout.set_font_description(font)
        for index, (start, end) in enumerate(self.passages):
            layout.set_text(str(index + 1), -1)
            wide, tall = layout.get_pixel_size()
            x = start / self.length * width + 5
            if (end - start) / self.length * width < wide + 16:
                continue
            cr.set_source_rgb(*GREEN)
            cr.rectangle(x, top, wide + 8, tall)
            cr.fill()
            cr.set_source_rgb(1, 1, 1)
            cr.move_to(x + 4, top)
            PangoCairo.show_layout(cr, layout)

    def _draw_flags(self, cr, width: int, height: int) -> None:
        """A name is shown while there is room for it."""
        layout = self.create_pango_layout('')
        font = self.get_pango_context().get_font_description().copy()
        font.set_size(round(font.get_size() * 0.78))
        font.set_weight(Pango.Weight.BOLD)
        layout.set_font_description(font)
        layout.set_ellipsize(Pango.EllipsizeMode.END)
        places = [m.at / self.length * width for m in self.markers]
        self._labels = {}
        for index, marker in enumerate(self.markers):
            x = places[index]
            paint = PAINT[colour_of(marker.name, self._names)]
            cr.set_source_rgb(*paint)
            cr.rectangle(x, 0 if self._flags else 0, 2, height)
            cr.fill()
            room = (places[index + 1] if index + 1 < len(places)
                    else width) - x - 4
            if not self._flags or not marker.name or room < 24:
                continue
            layout.set_width(-1)
            layout.set_text(marker.name, -1)
            wide = min(room, layout.get_pixel_size()[0] + 12)
            layout.set_width(int((wide - 10) * Pango.SCALE))
            self._labels[index] = wide
            cr.rectangle(x, 0, wide, FLAGS - 2)
            cr.fill()
            cr.set_source_rgb(1, 1, 1)
            cr.move_to(x + 6, (FLAGS - 2 - layout.get_pixel_size()[1]) / 2)
            PangoCairo.show_layout(cr, layout)


class SentenceRow(Gtk.ListBoxRow):
    __gtype_name__ = 'CarnetSentenceRow'

    def __init__(self, said: Said, speaker: str):
        super().__init__(css_classes=['derush-sentence'])
        self.start, self.end, self.text = said.start, said.end, said.text
        self.other = said.other
        self.flags = wrap_box(4, 4)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                      margin_top=6, margin_bottom=6, margin_start=10,
                      margin_end=10)
        if speaker:
            box.append(Gtk.Label(label=speaker, xalign=0, css_classes=[
                'caption', 'dim-label'],
                ellipsize=Pango.EllipsizeMode.END))
        box.append(self.flags)
        line = Gtk.Box(spacing=8)
        line.append(Gtk.Label(label=said.text, xalign=0, wrap=True,
                              hexpand=True,
                              wrap_mode=Pango.WrapMode.WORD_CHAR))
        if said.other:
            words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                            hexpand=True)
            text = line.get_first_child()
            line.remove(text)
            words.append(text)
            words.append(Gtk.Label(
                label=said.other, xalign=0, wrap=True,
                wrap_mode=Pango.WrapMode.WORD_CHAR,
                css_classes=['derush-translated']))
            line.append(words)
        self.number = Gtk.Label(valign=Gtk.Align.START, visible=False,
                                css_classes=['derush-number'])
        line.append(self.number)
        box.append(line)
        self.set_child(box)


class WordsButton(Gtk.Button):
    """Writes what is said in a media, or translates it: seen only when
    one of them is left to do."""

    __gtype_name__ = 'CarnetWordsButton'

    def __init__(self, window):
        super().__init__(visible=False, focus_on_click=False,
                         valign=Gtk.Align.CENTER, halign=Gtk.Align.START,
                         css_classes=['derush-ask'])
        self._window, self._uuid = window, ''
        self.connect('clicked', self._on_clicked)

    def _on_clicked(self, _button) -> None:
        self._window.ask_words(self._uuid)
        self.offer(self._uuid)

    def offer(self, uuid: str) -> None:
        self._uuid = uuid
        found = self._window.words_job(uuid)
        self.set_visible(found is not None)
        if found is None:
            return
        _media, write, job = found
        self.set_sensitive(job is None)
        if job is None:
            self.set_label(_('Transcribe') if write else _('Translate'))
        elif job.fraction < 0.01:       # a short text goes in one step
            self.set_label(_('Transcribing…') if write
                           else _('Translating…'))
        else:
            self.set_label((_('Transcribing… %d%%') if write else
                            _('Translating… %d%%'))
                           % round(100 * job.fraction))


class Words(Gtk.ScrolledWindow):
    """What is said, beside what plays: the sentence heard is lit, those
    kept are green with the number of their passage. A click plays it."""

    __gtype_name__ = 'CarnetRushWords'

    def __init__(self, said: list[Said], seek: Callable[[float], None],
                 **properties):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER,
                         vexpand=True, css_classes=['card'], **properties)
        self.rows: list[SentenceRow] = []
        self.current: SentenceRow | None = None
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                css_classes=['derush-words'])
        self.list.connect('row-activated',
                          lambda _l, row: seek(row.start)
                          if isinstance(row, SentenceRow) else None)
        before = ''
        for one in said:
            row = SentenceRow(one, one.who if one.who != before else '')
            before = one.who
            self.rows.append(row)
            self.list.append(row)
        self.set_child(self.list)

    def follow(self, seconds: float) -> None:
        """Light the sentence heard now."""
        if self.current is not None and \
                self.current.start - 0.05 <= seconds < self.current.end:
            return
        row = next((r for r in self.rows
                    if r.start - 0.05 <= seconds < r.end), None)
        if row is not None and row is not self.current:
            self.select(row)

    def select(self, row: SentenceRow) -> None:
        if self.current is not None:
            self.current.remove_css_class('now')
        self.current = row
        row.add_css_class('now')
        found, area = row.compute_bounds(self.list)
        if found:
            place = self.get_vadjustment()
            top, page = place.get_value(), place.get_page_size()
            if area.get_y() < top or \
                    area.get_y() + area.get_height() > top + page:
                place.set_value(area.get_y() - page / 3)

    def show_choice(self, passages: list[tuple[float, float]]) -> None:
        for row in self.rows:
            for name, on in (
                    ('kept', holds(passages, row.start, row.end)),
                    ('partly', any(min(b, row.end) - max(a, row.start) > 0.2
                                   for a, b in passages))):
                (row.add_css_class if on else row.remove_css_class)(name)
            row.number.set_visible(False)
        for index, (start, end) in enumerate(passages):
            row = next((r for r in self.rows if min(end, r.end)
                        - max(start, r.start) > 0.2), None)
            if row is not None and len(passages) > 1:
                row.number.set_label(
                    f'{row.number.get_label()}, {index + 1}'
                    if row.number.get_visible() else str(index + 1))
                row.number.set_visible(True)


class Pile(Gtk.Box):
    """What was kept, or rejected, beside the picture: the last one over
    the others, its name and how many. A click shows them all, to see one
    again."""

    __gtype_name__ = 'CarnetPile'
    WIDTH, HEIGHT = 112, 63
    THUMB = (144, 81)

    def __init__(self, window, state: str, name: str):
        super().__init__(valign=Gtk.Align.CENTER, width_request=self.WIDTH,
                         css_classes=['derush-pile', state])
        self._window, self._state, self._name = window, state, name
        self._shown: tuple | None = None
        self.set_hexpand(False)     # whatever the button asks
        self.button = Gtk.MenuButton(
            focus_on_click=False, hexpand=True,
            css_classes=['flat'], direction=Gtk.ArrowType.RIGHT
            if state == 'left' else Gtk.ArrowType.LEFT)
        self.button.set_create_popup_func(
            lambda button: button.set_popover(self._all()))
        self.append(self.button)

    def refresh(self) -> None:
        found = self._window.pile(self._state)
        shown = found[:1], len(found)
        if shown == self._shown:
            return
        self._shown = shown
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for index in range(2):      # the edges of those under it
            box.append(Gtk.Box(
                css_classes=['derush-edge'], height_request=5,
                margin_start=14 - 7 * index, margin_end=14 - 7 * index,
                opacity=0.0 if len(found) < 3 - index else
                0.5 + 0.5 * index))
        if found:
            item = self._window.items[found[0]]
            self._window.page.loader.request(item)
            box.append(small_picture(item, self.WIDTH, self.HEIGHT))
        else:
            box.append(Gtk.Box(height_request=self.HEIGHT,
                               css_classes=['derush-empty']))
        box.append(Gtk.Label(label=self._name, margin_top=10,
                             css_classes=['heading']))
        box.append(Gtk.Label(label=str(len(found)),
                             css_classes=['dim-label', 'numeric']))
        self.button.set_child(box)
        self.button.set_sensitive(bool(found))

    def _all(self) -> Gtk.Popover:
        popover = Gtk.Popover()
        flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE,
                           min_children_per_line=2, max_children_per_line=4,
                           column_spacing=8, row_spacing=8,
                           homogeneous=True)
        shown = set(self._window.pile(self._state))
        for uuid in (u for u in self._window.order if u in shown):
            item = self._window.items[uuid]
            self._window.page.loader.request(item)
            picture = Gtk.Overlay(child=small_picture(item, *self.THUMB))
            picture.add_overlay(Gtk.Label(
                label=duration_text(item.media.duration or 0),
                halign=Gtk.Align.END, valign=Gtk.Align.END, margin_end=5,
                margin_bottom=5, css_classes=['derush-time', 'numeric']))
            button = Gtk.Button(child=picture, tooltip_text=' · '.join(
                filter(None, (item.media.captured_at[11:16],
                              item.media.place))),
                css_classes=['flat', 'check-picture'])

            def again(_button, one=uuid) -> None:
                popover.popdown()
                GLib.idle_add(self._window.open, one)
            button.connect('clicked', again)
            flow.append(button)
        popover.set_child(Gtk.ScrolledWindow(
            child=flow, hscrollbar_policy=Gtk.PolicyType.NEVER,
            propagate_natural_height=True, propagate_natural_width=True,
            max_content_height=460))
        return popover


class NamePopover(Gtk.Popover):
    """Asks a name: written, or taken among those known (`known`: with
    their style), which follow what is written. `settle` hears it."""

    __gtype_name__ = 'CarnetNamePopover'
    MOST = 12

    def __init__(self, over: Gtk.Widget, what: str,
                 known: list[tuple[str, str]],
                 settle: Callable[[str], None], name: str = '',
                 place: Gdk.Rectangle | None = None,
                 closed: Callable[[], None] | None = None,
                 remove: Callable[[], None] | None = None):
        super().__init__()
        self._known, self._settle, self._done = known, settle, closed
        self.entry = Gtk.Entry(text=name, placeholder_text=what,
                               width_chars=24, hexpand=True)
        self.entry.connect('activate', lambda e: self._take(e.get_text()))
        line = Gtk.Box(spacing=6)
        line.append(self.entry)
        if remove is not None:
            button = Gtk.Button(icon_name='user-trash-symbolic',
                                tooltip_text=_('Remove'),
                                css_classes=['flat'])

            def take_away(_button) -> None:
                self.popdown()
                remove()
            button.connect('clicked', take_away)
            line.append(button)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.append(line)
        self._chips = wrap_box(4, 4)
        if known:
            box.append(self._chips)
            self.entry.connect('changed', lambda _e: self._offer())
        self._written = name
        self._offer()
        self.set_child(box)
        self.set_parent(over)
        if place is not None:
            self.set_pointing_to(place)
        self.connect('closed', self._on_closed)
        self.connect('map', lambda _p: self.entry.grab_focus())

    def _offer(self) -> None:
        clear_box(self._chips)
        text = self.entry.get_text()
        wanted = '' if text == self._written else fold(text.strip())
        for name, style in [k for k in self._known
                            if wanted in fold(k[0])][:self.MOST]:
            chip = Gtk.Button(label=name, css_classes=style.split())
            chip.connect('clicked', lambda _b, n=name: self._take(n))
            self._chips.append(chip)

    def _take(self, name: str) -> None:
        self.popdown()
        self._settle(name)

    def _on_closed(self, _popover) -> None:
        GLib.idle_add(self.unparent)
        if self._done is not None:
            self._done()
