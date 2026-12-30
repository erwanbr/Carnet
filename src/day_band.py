# day_band.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The day at a glance, on the Dashboard: a band in the light of its
hours (night, golden hour, day), its events and its photos where they
fall, and a line where one is now."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from gi.repository import Gdk, GLib, Graphene, Gsk, Gtk, Pango

from .db import AUDIO, PHOTO, AgendaItem
from .widgets import photo_ratio

DAWN, NIGHTFALL = 5, 21         # hours shown, at least
SUN_LINE = 32                   # px, for the hours of the sun
LANE = 56                       # px, a line of events
PRINTS = 48                     # px, the line of the photos
HOURS = 24                      # px, the hours under them
PRINT_HEIGHT = 38               # px
PRINT_WIDEST = 60               # px
EVENT_NARROWEST = 156          # px, an event is never narrower
GAP = 4                         # px, between two events or two photos
NOW_EVERY = 30                  # seconds

NIGHT = (0.15, 0.18, 0.35)
DUSK = (0.36, 0.33, 0.53)
RED_SKY = (0.93, 0.52, 0.35)
GOLD = (0.99, 0.84, 0.60)
MORNING = (0.86, 0.93, 0.99)
NOON = (0.80, 0.90, 0.99)


@dataclass
class Sky:
    """The hours (6.5 is half past six) of the sun; `polar`: 'day' or
    'night' when it does not set or rise."""

    sunrise: float | None = None
    sunset: float | None = None
    golden_until: float | None = None
    golden_from: float | None = None
    polar: str = ''


def hour_of(moment: datetime, day: date) -> float:
    """The hour of a moment in `day`: past 24 the day after."""
    return (moment.hour + moment.minute / 60
            + 24 * (moment.date() - day).days)


def hours(text: str | None) -> float | None:
    """8.5 for '08:30'; None if it is no time."""
    try:
        hour, minute = (text or '').split(':')
        return int(hour) + int(minute) / 60
    except ValueError:
        return None


def span(sky: Sky | None, times: list[float]) -> tuple[int, int]:
    """The first and last hours shown: from before the sun to after it,
    and all that the day holds."""
    first, last = DAWN, NIGHTFALL
    if sky is not None and sky.sunrise is not None \
            and sky.sunset is not None:
        first = min(first, int(sky.sunrise) - 1)
        last = max(last, int(sky.sunset) + 2)
    for time in times:
        first = min(first, int(time))
        last = max(last, int(time) + 1)
    return max(0, first), min(24, last)


def lanes(boxes: list[tuple[float, float]]) -> list[int]:
    """The line each box (left, right) goes on: the first where nothing
    is under it. The boxes come by their left."""
    ends: list[float] = []
    found = []
    for left, right in boxes:
        for line, end in enumerate(ends):
            if left >= end + GAP:
                ends[line] = right
                found.append(line)
                break
        else:
            found.append(len(ends))
            ends.append(right)
    return found


def group(times: list[float], apart: float) -> list[list[int]]:
    """The indexes of the times (sorted) put together so that two groups
    start at least `apart` hours from each other."""
    found: list[list[int]] = []
    begun = 0.0
    for index, time in enumerate(times):
        if found and time - begun < apart:
            found[-1].append(index)
        else:
            found.append([index])
            begun = time
    return found


def _light(sky: Sky | None) -> list[tuple[float, tuple]]:
    """The colours of the sky by hour."""
    if sky is None:
        return [(0, MORNING), (12, NOON), (24, MORNING)]
    if sky.polar or sky.sunrise is None or sky.sunset is None:
        return [(0, NIGHT), (12, DUSK), (24, NIGHT)] \
            if sky.polar == 'night' \
            else [(0, GOLD), (6, MORNING), (12, NOON), (18, MORNING),
                  (24, GOLD)]
    rise, down = sky.sunrise, sky.sunset
    middle = (rise + down) / 2
    until = min(sky.golden_until or rise + 0.6, middle)
    since = max(sky.golden_from or down - 0.6, middle)
    return [(rise - 1.9, NIGHT), (rise - 0.5, DUSK), (rise, RED_SKY),
            (until, GOLD), (min(until + 1.1, middle), MORNING),
            (middle, NOON), (max(since - 1.1, middle), MORNING),
            (since, GOLD), (down, RED_SKY), (down + 0.5, DUSK),
            (down + 1.9, NIGHT)]


class DayBand(Gtk.Widget):
    """See the module. `events` have a start time; `items` are the media
    of the day (as Media holds them)."""

    __gtype_name__ = 'CarnetDayBand'

    def __init__(self, day: date, sky: Sky | None,
                 events: list[AgendaItem], items: list, loader,
                 open_event: Callable[[AgendaItem], None],
                 open_media: Callable[[str], None]):
        super().__init__(hexpand=True, has_tooltip=True,
                         css_classes=['day-band'],
                         overflow=Gtk.Overflow.HIDDEN)
        self.day, self.sky, self.loader = day, sky, loader
        self.events = sorted((e for e in events
                              if hours(e.start_time) is not None),
                             key=lambda e: hours(e.start_time))
        timed = [(hours((i.media.captured_at or '')[11:16]), n, i)
                 for n, i in enumerate(items)]
        timed = sorted(t for t in timed if t[0] is not None)
        self.times = [t[0] for t in timed]
        self.items = [t[2] for t in timed]
        self.span = span(sky, self.times + [
            hours(t) for e in self.events
            for t in (e.start_time, e.end_time) if hours(t) is not None])
        self._groups: tuple[int, list] = (0, [])
        self._listened: dict = {}
        self._timer = 0
        self._buttons = []
        for event in self.events:
            words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            valign=Gtk.Align.CENTER)
            words.append(Gtk.Label(label=event.title, xalign=0,
                                   ellipsize=Pango.EllipsizeMode.END,
                                   css_classes=['heading']))
            when = event.start_time + (f'–{event.end_time}'
                                       if event.end_time else '')
            words.append(Gtk.Label(
                label=' · '.join(t for t in (when, event.location) if t),
                xalign=0, ellipsize=Pango.EllipsizeMode.END,
                css_classes=['caption', 'numeric']))
            button = Gtk.Button(
                child=words, css_classes=['band-event'],
                tooltip_text='\n'.join(t for t in (
                    event.title, when, event.location, event.details) if t))
            button.connect('clicked', lambda _b, e=event: open_event(e))
            button.set_parent(self)
            self._buttons.append(button)
        self._sun = []
        if sky is not None and not sky.polar and sky.sunrise is not None \
                and sky.sunset is not None:
            for icon, hour in (('daytime-sunrise-symbolic', sky.sunrise),
                               ('daytime-sunset-symbolic', sky.sunset)):
                label = Gtk.Box(spacing=4, css_classes=['band-sun'],
                                can_target=False)
                label.append(Gtk.Image(icon_name=icon, pixel_size=14))
                minutes = round(hour * 60)
                label.append(Gtk.Label(
                    label='%02d:%02d' % (minutes // 60 % 24, minutes % 60),
                    css_classes=['caption', 'numeric']))
                label.set_parent(self)
                self._sun.append((label, hour))
        self._pill = None
        if day == date.today():
            self._pill = Gtk.Label(css_classes=['band-now', 'numeric'],
                                   can_target=False)
            self._pill.set_parent(self)
            self._tell_now()
        click = Gtk.GestureClick()
        click.connect('released', lambda _g, _n, x, y: self._clicked(
            x, y, open_media))
        self.add_controller(click)
        move = Gtk.EventControllerMotion()
        move.connect('motion', lambda _c, x, y: self.set_cursor_from_name(
            'pointer' if self._at(x, y) is not None else None))
        self.add_controller(move)
        self.connect('query-tooltip', self._on_tooltip)

    # -- life -------------------------------------------------------------

    def do_map(self) -> None:
        Gtk.Widget.do_map(self)
        if self._pill is not None and not self._timer:
            self._tell_now()
            self._timer = GLib.timeout_add_seconds(NOW_EVERY, self._tick)

    def do_unmap(self) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        for item, handler in self._listened.items():
            item.disconnect(handler)
        self._listened = {}
        Gtk.Widget.do_unmap(self)

    def do_dispose(self) -> None:
        child = self.get_first_child()
        while child is not None:
            child.unparent()
            child = self.get_first_child()

    def _tick(self) -> bool:
        self._tell_now()
        self.queue_allocate()
        self.queue_draw()
        return GLib.SOURCE_CONTINUE

    def _tell_now(self) -> None:
        now = datetime.now()
        self.now = now.hour + now.minute / 60
        self._pill.set_label(now.strftime('%H:%M'))

    # -- places -----------------------------------------------------------

    def _x(self, hour: float, width: float) -> float:
        first, last = self.span
        return (hour - first) / (last - first) * width

    def _boxes(self, width: int) -> list[tuple[float, float]]:
        """(left, right) of each event."""
        found = []
        for event in self.events:
            start = hours(event.start_time)
            end = hours(event.end_time) or start
            left = self._x(start, width)
            right = max(self._x(end, width), left + EVENT_NARROWEST)
            if right > width - GAP:
                left = max(GAP, min(left, width - GAP - EVENT_NARROWEST))
                right = width - GAP
            found.append((left, right))
        return found

    def do_get_request_mode(self):
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation, for_size):
        if orientation == Gtk.Orientation.HORIZONTAL:
            return 240, 800, -1, -1
        lines = lanes(self._boxes(for_size if for_size > 0 else 800))
        height = SUN_LINE + HOURS + (max(lines) + 1) * LANE if lines \
            else SUN_LINE + HOURS
        height += PRINTS if self.items else 0
        return max(height, 84), max(height, 84), -1, -1

    def _put(self, child, x: float, y: float, width: int,
             height: int) -> None:
        child.allocate(width, height, -1, Gsk.Transform.new().translate(
            Graphene.Point().init(round(x), round(y))))

    def do_size_allocate(self, width, height, _baseline):
        boxes = self._boxes(width)
        for button, (left, right), line in zip(self._buttons, boxes,
                                               lanes(boxes)):
            # Measured first, as GTK wants of what it allocates.
            least = button.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
            wide = max(int(right - left), least)
            button.measure(Gtk.Orientation.VERTICAL, wide)
            self._put(button, left, SUN_LINE + line * LANE, wide, LANE - 6)
        for n, (label, hour) in enumerate(self._sun):
            wide = label.measure(Gtk.Orientation.HORIZONTAL, -1)[1]
            high = label.measure(Gtk.Orientation.VERTICAL, wide)[1]
            x = self._x(hour, width) + (6 if n else -wide - 6)
            self._put(label, max(GAP, min(x, width - wide - GAP)), 7, wide,
                      high)
        if self._pill is not None:
            wide = self._pill.measure(Gtk.Orientation.HORIZONTAL, -1)[1]
            high = self._pill.measure(Gtk.Orientation.VERTICAL, wide)[1]
            x = self._x(self.now, width) - wide / 2
            self._pill.set_child_visible(
                self.span[0] <= self.now <= self.span[1])
            self._put(self._pill, max(0, min(x, width - wide)), 5, wide,
                      high)

    # -- photos -----------------------------------------------------------

    def _shown(self) -> list[tuple[float, float, float, object, int]]:
        """(x, width, height, media, how many it stands for) of the
        photos, videos and sounds shown."""
        width = self.get_width()
        if self._groups[0] == width or not width:
            return self._groups[1]
        first, last = self.span
        found = []
        for indexes in group(self.times, (PRINT_WIDEST + GAP)
                             * (last - first) / width):
            best = max((self.items[i] for i in indexes),
                       key=lambda i: (not i.media.veiled,
                                      i.media.kind != AUDIO,
                                      i.media.kind == PHOTO,
                                      i.media.rating))
            ratio = 1.0 if best.media.kind == AUDIO \
                else photo_ratio(best.media)
            wide, high = PRINT_HEIGHT / ratio, float(PRINT_HEIGHT)
            if wide > PRINT_WIDEST:
                wide, high = PRINT_WIDEST, PRINT_WIDEST * ratio
            x = min(self._x(self.times[indexes[0]], width),
                    width - wide - GAP)
            found.append((max(GAP, x), wide, high, best, len(indexes)))
        self._groups = (width, found)
        for _x, _w, _h, item, _count in found:
            if item.media.kind != AUDIO and item not in self._listened:
                self._listened[item] = item.connect(
                    'notify::texture', lambda *_a: self.queue_draw())
                self.loader.request(item)
        return found

    def _prints_top(self) -> float:
        return self.get_height() - HOURS - PRINTS + 4

    def _at(self, x: float, y: float):
        top = self._prints_top()
        for left, wide, _high, item, count in self._shown():
            if left <= x <= left + wide and top <= y <= top + PRINT_HEIGHT:
                return item, count
        return None

    def _clicked(self, x: float, y: float, open_media) -> None:
        found = self._at(x, y)
        if found is not None:
            open_media(found[0].media.uuid)

    def _on_tooltip(self, _widget, x, y, _keyboard, tooltip) -> bool:
        found = self._at(x, y)
        if found is None:
            return False
        media = found[0].media
        tooltip.set_text(' · '.join(t for t in (
            media.captured_at[11:16], media.caption or media.place) if t))
        return True

    # -- drawing ----------------------------------------------------------

    def _dark(self, hour: float) -> bool:
        sky = self.sky
        if sky is None:
            return False
        if sky.polar or sky.sunrise is None or sky.sunset is None:
            return sky.polar == 'night'
        return hour < sky.sunrise or hour > sky.sunset + 0.25

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        width, height = self.get_width(), self.get_height()
        area = Graphene.Rect().init(0, 0, width, height)
        import cairo
        cr = snapshot.append_cairo(area)
        light = cairo.LinearGradient(0, 0, width, 0)
        first, last = self.span
        for hour, colour in _light(self.sky):
            # Outside, cairo would bring it back to the edge.
            light.add_color_stop_rgb((hour - first + 24) / 72, *colour)
        light.set_matrix(cairo.Matrix(
            (last - first) / 72, 0, 0, 1, width * 24 / 72, 0))
        cr.set_source(light)
        cr.paint()
        for hour in range(first + 1, last):
            cr.set_source_rgba(*((1, 1, 1, 0.22) if self._dark(hour)
                                 else (0, 0, 0, 0.09)))
            cr.rectangle(round(self._x(hour, width)), 0, 1, height - HOURS)
            cr.fill()
        self._draw_hours(snapshot, width, height)
        for shown in self._shown():
            self._draw_print(snapshot, *shown)
        if self._pill is not None and first <= self.now <= last:
            red = Gdk.RGBA()
            red.parse('#e01b24')
            snapshot.append_color(red, Graphene.Rect().init(
                round(self._x(self.now, width)) - 1, 0, 2, height - HOURS))
        child = self.get_first_child()
        while child is not None:
            self.snapshot_child(child, snapshot)
            child = child.get_next_sibling()

    def _text(self, text: str, size: int, bold: bool = False):
        layout = self.create_pango_layout(text)
        font = self.get_pango_context().get_font_description().copy()
        font.set_absolute_size(size * Pango.SCALE)
        if bold:
            font.set_weight(Pango.Weight.BOLD)
        layout.set_font_description(font)
        return layout

    def _draw_hours(self, snapshot, width: int, height: int) -> None:
        first, last = self.span
        each = width / (last - first)
        step = next((n for n in (1, 2, 3, 4) if n * each >= 58), 6)
        for hour in range(first + 1, last):
            if hour % step:
                continue
            layout = self._text(f'{hour:02d}:00', 12)
            wide = layout.get_pixel_size()[0]
            colour = Gdk.RGBA()
            colour.parse('rgba(255,255,255,0.9)' if self._dark(hour)
                         else 'rgba(0,0,0,0.62)')
            snapshot.save()
            snapshot.translate(Graphene.Point().init(
                self._x(hour, width) - wide / 2, height - HOURS + 3))
            snapshot.append_layout(layout, colour)
            snapshot.restore()

    def _draw_print(self, snapshot, x: float, wide: float, high: float,
                    item, count: int) -> None:
        top = self._prints_top() + (PRINT_HEIGHT - high) / 2
        area = Graphene.Rect().init(x, top, wide, high)
        shape = Gsk.RoundedRect()
        shape.init_from_rect(area, 5)
        shade, paper, ink = Gdk.RGBA(), Gdk.RGBA(), Gdk.RGBA()
        shade.parse('rgba(0,0,0,0.35)')
        paper.parse('rgba(255,255,255,0.93)')
        ink.parse('#1c5fb4')
        snapshot.append_outset_shadow(shape, shade, 0, 1, 0, 3)
        snapshot.push_rounded_clip(shape)
        snapshot.append_color(paper, area)
        if item.media.kind == AUDIO:
            icon = Gtk.IconTheme.get_for_display(
                self.get_display()).lookup_icon(
                    'audio-input-microphone-symbolic', None, 16,
                    self.get_scale_factor(), self.get_direction(), 0)
            snapshot.save()
            snapshot.translate(Graphene.Point().init(
                x + (wide - 16) / 2, top + (high - 16) / 2))
            icon.snapshot_symbolic(snapshot, 16, 16, [ink] * 4)
            snapshot.restore()
        elif item.texture is not None:
            if item.media.veiled:
                snapshot.push_blur(9)
            snapshot.append_texture(item.texture, area)
            if item.media.veiled:
                snapshot.pop()
        snapshot.pop()
        if count > 1:       # those it stands for, taken around then
            layout = self._text(str(count), 10, True)
            text_wide, text_high = layout.get_pixel_size()
            side = max(text_wide + 8, 16)
            badge = Graphene.Rect().init(x + wide - side + 4, top - 5,
                                         side, 16)
            pill = Gsk.RoundedRect()
            pill.init_from_rect(badge, 8)
            white = Gdk.RGBA()
            white.parse('white')
            snapshot.push_rounded_clip(pill)
            snapshot.append_color(ink, badge)
            snapshot.pop()
            snapshot.save()
            snapshot.translate(Graphene.Point().init(
                badge.get_x() + (side - text_wide) / 2,
                badge.get_y() + (16 - text_high) / 2))
            snapshot.append_layout(layout, white)
            snapshot.restore()
