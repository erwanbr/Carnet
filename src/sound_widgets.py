# sound_widgets.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What is shown of a sound with a problem (see `sound_check`): its name
and icon, where it is, and the wave with the bad passages coloured."""

from __future__ import annotations

from collections.abc import Callable
from gettext import gettext as _
from gettext import ngettext

import cairo
from gi.repository import Adw, Gtk, Pango, PangoCairo

from .media import duration_text
from .sound_check import (CLIPPED, LOST, LOW, SILENT, Problem, Sound,
                          wave)

ICONS = {CLIPPED: 'audio-volume-high-symbolic',
         LOW: 'audio-volume-low-symbolic',
         SILENT: 'audio-volume-muted-symbolic',
         LOST: 'microphone-disabled-symbolic'}
BEFORE = 2.0                # seconds heard before a bad passage
AXIS = 20                   # pixels, for the times under the wave
STEPS = (5, 10, 30, 60, 120, 300, 600, 1200, 1800, 3600)


def problem_name(kind: str) -> str:
    return {CLIPPED: _('Clipped'), LOW: _('Too low'),
            SILENT: _('Silent'), LOST: _('Mic lost')}[kind]


def level_text(level: float) -> str:
    return _('%s dB') % f'{round(level)}'.replace('-', '−')


def length_text(seconds: float) -> str:
    """'23 s', '1 min 14 s'."""
    minutes, seconds = divmod(max(1, round(seconds)), 60)
    if not minutes:
        return _('%d s') % seconds
    if not seconds:
        return _('%d min') % minutes
    return _('%(minutes)d min %(seconds)d s') % {
        'minutes': minutes, 'seconds': seconds}


def extent(problem: Problem) -> str:
    """How much of the recording is concerned."""
    if problem.kind in (LOW, SILENT):
        return _('whole recording')
    return length_text(sum(e - s for s, e in problem.spans))


def summary(problems: list[Problem]) -> str:
    """'Mic lost · 1 min 14 s' for the worst problem."""
    return f'{problem_name(problems[0].kind)} · {extent(problems[0])}'


def _span_text(problem: Problem, span: tuple[float, float]) -> str:
    start, end = duration_text(span[0]), duration_text(span[1])
    if start == end:
        return (_('Clipped at %s') if problem.kind == CLIPPED
                else _('Nothing at %s')) % start
    return (_('Clipped from %(start)s to %(end)s')
            if problem.kind == CLIPPED
            else _('Nothing from %(start)s to %(end)s')) % {
                'start': start, 'end': end}


def explain(problem: Problem, sound: Sound) -> tuple[str, str]:
    """(what is heard, what it means) for a problem as a whole."""
    if problem.kind == SILENT:
        return (_('Nothing was recorded'),
                _('No sound on any track: a cable, a muted input or a '
                  'level at zero'))
    if problem.kind == LOW:
        voice = max(t.voice for t in sound.spoken)
        return (_('The voice is at %s') % level_text(voice),
                _('It can be raised in the edit, but the noise of the '
                  'place comes up with it'))
    title = _span_text(problem, problem.spans[0])
    more = len(problem.spans) - 1
    if more:
        title = ngettext('%(what)s, and %(count)d more time',
                         '%(what)s, and %(count)d more times', more) % {
                             'what': title, 'count': more}
    meaning = _('The loudest words are cut off: this cannot be repaired '
                'well') if problem.kind == CLIPPED else _(
        'Even the noise of the place is gone: a cable, a battery or the '
        'radio link')
    if problem.tracks:
        tracks = ', '.join(map(str, problem.tracks))
        meaning = ngettext('Only on track %s', 'Only on tracks %s',
                           len(problem.tracks)) % tracks
    return title, meaning


def listen_from(span: tuple[float, float]) -> float:
    """Where to play from to hear a passage come."""
    return max(0.0, span[0] - BEFORE)


def play_button(seconds: float,
                play: Callable[[float], None]) -> Gtk.Button:
    """A button that plays from a time, and says which."""
    text = duration_text(seconds)
    button = Gtk.Button(
        child=Adw.ButtonContent(icon_name='media-playback-start-symbolic',
                                label=text),
        tooltip_text=_('Listen from %s') % text,
        valign=Gtk.Align.CENTER, css_classes=['flat', 'numeric'])
    button.connect('clicked', lambda _b: play(seconds))
    return button


class SoundWave(Gtk.DrawingArea):
    """The wave of a sound, its bad passages coloured; a click plays from
    there (`seek`)."""

    __gtype_name__ = 'CarnetSoundWave'

    def __init__(self, height: int = 150,
                 seek: Callable[[float], None] | None = None):
        super().__init__(content_height=height, hexpand=True)
        self._levels = b''
        self._problems: list[Problem] = []
        self._duration = 0.0    # of the wave as drawn
        self._recorded = 0.0    # of the sound itself
        self._bars: list[float] = []
        self.position: float | None = None
        self.stops = 0.0        # where a video cut short stops
        self.set_draw_func(self._draw)
        if seek is not None:
            click = Gtk.GestureClick()
            click.connect('pressed', lambda _g, _n, x, _y: seek(
                max(0.0, min(1.0, x / max(1, self.get_width())))
                * self._duration))
            self.add_controller(click)
            self.set_cursor_from_name('pointer')

    def show_sound(self, levels: bytes, sound: Sound,
                   problems: list[Problem], video=None) -> None:
        """`video`: a video cut short (`video_check.Video`), drawn as long
        as it should be, what it lost hatched."""
        self._levels, self._problems = levels, problems
        self._recorded = sound.duration
        self._duration = max(sound.duration,
                             video.duration if video is not None else 0.0)
        self.stops = video.stops if video is not None else 0.0
        self._bars = []
        self.position = None
        self.queue_draw()

    def set_position(self, seconds: float | None) -> None:
        if seconds != self.position:
            self.position = seconds
            self.queue_draw()

    def _draw(self, _area, cr, width: int, height: int) -> None:
        length = self._duration
        if length <= 0 or width <= 0:
            return
        tall = height - AXIS
        heard = self._recorded / length * width     # where the sound ends
        count = max(1, int(heard) // 4)
        if len(self._bars) != count:
            self._bars = wave(self._levels, count)
        zones = [(s, e) for p in self._problems for s, e in p.spans]
        whole = any(p.kind in (LOW, SILENT) for p in self._problems)
        for start, end in zones:
            cr.set_source_rgba(0.9, 0.65, 0.04, 0.12 if whole else 0.28)
            cr.rectangle(start / length * width, 0,
                         max(3, (end - start) / length * width), tall)
            cr.fill()
        style = self.get_color()
        bars = len(self._bars)
        if not bars:            # no sound, or not listened to yet
            cr.set_source_rgba(style.red, style.green, style.blue, 0.3)
            cr.rectangle(0, tall / 2 - 1, width, 2)
            cr.fill()
        for index, level in enumerate(self._bars):
            since = index / bars * self._recorded
            until = (index + 1) / bars * self._recorded
            if any(s < until and e > since for s, e in zones):
                cr.set_source_rgb(0.78, 0.27, 0.0)
            else:
                cr.set_source_rgb(0.38, 0.63, 0.92)
            half = max(1.0, level * (tall / 2 - 4))
            cr.rectangle(index / bars * heard, tall / 2 - half,
                         max(1.0, heard / bars - 1.5), 2 * half)
            cr.fill()
        if 0 < self.stops < length:
            self._missing(cr, self.stops / length * width, width, tall)
        if self.position is not None:
            cr.set_source_rgba(style.red, style.green, style.blue, 0.9)
            cr.rectangle(min(self.position / length, 1) * width - 1, 0, 2,
                         tall)
            cr.fill()
        self._times(cr, width, height, style)

    @staticmethod
    def _missing(cr: cairo.Context, start: float, end: float,
                 tall: float) -> None:
        """The end a video lost: hatched."""
        cr.save()
        cr.rectangle(start, 0, end - start, tall)
        cr.clip()
        cr.set_source_rgba(0.9, 0.38, 0.0, 0.12)
        cr.paint()
        cr.set_source_rgba(0.9, 0.38, 0.0, 0.45)
        cr.set_line_width(2)
        for x in range(int(start - tall), int(end), 9):
            cr.move_to(x, tall)
            cr.line_to(x + tall, 0)
        cr.stroke()
        cr.restore()
        cr.set_source_rgb(0.9, 0.38, 0.0)
        cr.rectangle(start, 0, 2, tall)
        cr.fill()

    def _times(self, cr: cairo.Context, width: int, height: int,
               style) -> None:
        layout = self.create_pango_layout('')
        font = self.get_pango_context().get_font_description().copy()
        font.set_size(round(font.get_size() * 0.8))
        layout.set_font_description(font)
        cr.set_source_rgba(style.red, style.green, style.blue, 0.6)
        step = next((s for s in STEPS
                     if s / self._duration * width >= 56), 7200)
        for seconds in range(0, int(self._duration) + 1, step):
            layout.set_text(duration_text(seconds), -1)
            wide = layout.get_size()[0] / Pango.SCALE
            x = seconds / self._duration * width
            if x + wide <= width:
                cr.move_to(x, height - AXIS + 4)
                PangoCairo.show_layout(cr, layout)
