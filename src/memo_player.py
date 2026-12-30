# memo_player.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Listening to the voice memos from their note (see `voice_memo`): a
button after the time and length of each memo whose sound is in Files,
or `SoundBar` over a memo that has its own note.

The note itself is not changed: the buttons are only shown over it, and
the sounds found by the day and time of the memos."""

from __future__ import annotations

import threading
from collections.abc import Callable
from gettext import gettext as _

from gi.repository import GLib, Gtk

from . import roles, sound_check, voice_memo
from .db import Note, StoredFile
from .widgets import accent, let_go


class MemoPlayer:
    """The buttons over a `RichTextView`; one memo heard at a time."""

    def __init__(self, view, db, toast: Callable[[str], None]):
        self.view = view
        self.db = db
        self.toast = toast
        self.stream: Gtk.MediaFile | None = None
        self.playing = ''               # stored name of the memo heard
        self._note: Note | None = None
        self._files: list[StoredFile] = []
        self._source = 0
        view.buffer.connect('changed', lambda _b: self._later())
        view.connect('unmap', lambda _v: self.stop())

    def show(self, note: Note | None) -> None:
        """The note now in the view."""
        self._note = note if note is not None and \
            roles.is_of(note, roles.VOICE) else None
        self._files = self.db.files(note.project_id) if self._note else []
        self._later()

    def _later(self) -> None:
        # Once the note is settled: reloading the list shows no note,
        # then the same one, which must not cut the memo being heard.
        if not self._source:
            self._source = GLib.idle_add(self._sync)

    def _sync(self) -> bool:
        self._source = 0
        found = {}
        if self._note is not None:
            found = voice_memo.sounds(self.view.lines(), self._note.day,
                                      self._files)
        if self.playing not in {f.stored_name for f in found.values()}:
            self.stop()
        # The buttons there are first, each kept by its memo if it can.
        wanted = {f.stored_name for f in found.values()}
        old = {b.sound.stored_name: b
               for b in self.view.line_widgets.values()}
        free = self.view.spare_widgets() + [
            b for name, b in old.items() if name not in wanted]
        buttons = {}
        for line, sound in found.items():
            button = old.get(sound.stored_name) or (
                free.pop() if free else self._button())
            button.sound = sound
            buttons[line] = button
        self.view.set_line_widgets(buttons)
        self._update()
        return GLib.SOURCE_REMOVE

    def _button(self) -> Gtk.Button:
        button = Gtk.Button(focus_on_click=False,
                            css_classes=['flat', 'circular', 'memo-play'])
        button.set_cursor_from_name('default')
        button.connect('clicked', lambda b: self.toggle(b.sound))
        return button

    def _update(self) -> None:
        for button in self.view.line_widgets.values():
            heard = (button.sound.stored_name == self.playing
                     and self.stream is not None
                     and self.stream.get_playing())
            button.set_icon_name('media-playback-pause-symbolic' if heard
                                 else 'media-playback-start-symbolic')
            button.set_tooltip_text(_('Pause') if heard else _('Listen'))

    # -- listening --------------------------------------------------------

    def toggle(self, sound: StoredFile) -> None:
        """Hear this memo (from where it was paused), or pause it."""
        if self.stream is not None and self.playing == sound.stored_name:
            if self.stream.get_playing():
                self.stream.pause()
            else:
                self.stream.play()
            return
        self.stop()
        path = self.db.stored_path(sound)
        if path is None or not path.is_file():
            self.toast(_('The recording is not on this computer'))
            return
        self.playing = sound.stored_name
        self.stream = Gtk.MediaFile.new_for_filename(str(path))
        self.stream.connect('notify::playing', lambda *_a: self._update())
        self.stream.connect('notify::error', self._on_error)
        self.stream.play()
        self._update()

    def _on_error(self, stream, _param) -> None:
        error = stream.get_error()
        if error is None or stream is not self.stream:
            return
        self.stop()
        self.toast(_('The memo cannot be played: %s') % error.message)

    def stop(self) -> None:
        stream, self.stream, self.playing = self.stream, None, ''
        if stream is not None:
            let_go(stream)
        self._update()


class SoundBar(Gtk.Box):
    """One memo to listen to: a button, its wave (a click plays from
    there) and its length."""

    BAR = 6                     # pixels, of a bar and the gap after it

    def __init__(self, db, toast: Callable[[str], None]):
        super().__init__(spacing=14, visible=False)
        self.db = db
        self.toast = toast
        self.sound: StoredFile | None = None
        self.stream: Gtk.MediaFile | None = None
        self._levels = b''
        self._known: dict[str, bytes] = {}      # levels already read
        self.button = Gtk.Button(
            icon_name='media-playback-start-symbolic',
            valign=Gtk.Align.CENTER,
            css_classes=['circular', 'suggested-action', 'sound-play'])
        self.button.connect('clicked', lambda _b: self.toggle())
        self.wave = Gtk.DrawingArea(content_height=34, hexpand=True,
                                    valign=Gtk.Align.CENTER)
        self.wave.set_cursor_from_name('pointer')
        self.wave.set_draw_func(self._draw)
        click = Gtk.GestureClick()
        click.connect('pressed', lambda _g, _n, x, _y: self._seek(
            x / max(1, self.wave.get_width())))
        self.wave.add_controller(click)
        self.time = Gtk.Label(css_classes=['dim-label', 'numeric'])
        for widget in (self.button, self.wave, self.time):
            self.append(widget)
        self.connect('unmap', lambda _w: self.stop())

    def show_sound(self, sound: StoredFile | None, length: str) -> None:
        """`length`: as said in the note."""
        same = sound is not None and self.sound is not None and \
            sound.stored_name == self.sound.stored_name
        self.set_visible(sound is not None)
        if same:
            return
        self.stop()
        self.sound, self._length = sound, length
        self.time.set_label(length)
        self._levels = b''
        if sound is None:
            return
        name = sound.stored_name
        if name in self._known:
            self._levels = self._known[name]
            self.wave.queue_draw()
            return
        path = self.db.stored_path(sound)
        if path is None or not path.is_file() or \
                not sound_check.available():
            self.wave.queue_draw()
            return

        def work() -> None:
            try:
                levels = sound_check.check(path)[1]
            except Exception:  # noqa: BLE001 - heard without its wave
                levels = b''
            GLib.idle_add(ready, levels)

        def ready(levels: bytes) -> bool:
            self._known[name] = levels
            if self.sound is not None and self.sound.stored_name == name:
                self._levels = levels
                self.wave.queue_draw()
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    @property
    def heard(self) -> float:
        """How much was played, from 0 to 1."""
        if self.stream is None or not self.stream.get_duration():
            return 0.0
        return min(1.0, self.stream.get_timestamp()
                   / self.stream.get_duration())

    def _draw(self, _area, cr, width: int, height: int) -> None:
        count = max(1, width // self.BAR)
        bars = sound_check.wave(self._levels, count) if self._levels \
            else [0.0] * count
        colour = accent()
        step = width / max(1, len(bars))
        for index, level in enumerate(bars):
            played = index < self.heard * len(bars)
            cr.set_source_rgba(colour.red, colour.green, colour.blue,
                               1 if played else 0.45)
            tall = max(3, level * height)
            cr.rectangle(index * step, (height - tall) / 2, 3, tall)
            cr.fill()

    def _open(self) -> bool:
        if self.stream is not None:
            return True
        path = self.db.stored_path(self.sound) if self.sound else None
        if path is None or not path.is_file():
            self.toast(_('The recording is not on this computer'))
            return False
        self.stream = Gtk.MediaFile.new_for_filename(str(path))
        self.stream.connect('notify::playing', lambda *_a: self._update())
        self.stream.connect('notify::timestamp',
                            lambda *_a: self._update())
        self.stream.connect('notify::error', self._on_error)
        return True

    def toggle(self) -> None:
        if not self._open():
            return
        if self.stream.get_playing():
            self.stream.pause()
        else:
            self.stream.play()

    def _seek(self, share: float) -> None:
        if not self._open():
            return
        if not self.stream.get_playing():
            self.stream.play()
        length = self.stream.get_duration()
        if length and self.stream.is_seekable():
            self.stream.seek(int(max(0.0, min(1.0, share)) * length))

    def _update(self) -> None:
        playing = self.stream is not None and self.stream.get_playing()
        self.button.set_icon_name(
            'media-playback-pause-symbolic' if playing
            else 'media-playback-start-symbolic')
        self.button.set_tooltip_text(_('Pause') if playing
                                     else _('Listen'))
        at = self.stream.get_timestamp() / 1e6 \
            if self.stream is not None else 0
        self.time.set_label(voice_memo.length_text(at) if playing or at
                            else self._length)
        self.wave.queue_draw()

    def _on_error(self, stream, _param) -> None:
        error = stream.get_error()
        if error is None or stream is not self.stream:
            return
        self.stop()
        self.toast(_('The memo cannot be played: %s') % error.message)

    def stop(self) -> None:
        stream, self.stream = self.stream, None
        if stream is not None:
            let_go(stream)
            self._update()
