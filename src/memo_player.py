# memo_player.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Listening to the voice memos from their note (see `voice_memo`): a
button after the time and length of each memo whose sound is in Files.

The note itself is not changed: the buttons are only shown over it, and
the sounds found by the day and time of the memos."""

from __future__ import annotations

from collections.abc import Callable
from gettext import gettext as _

from gi.repository import GLib, Gtk

from . import roles, voice_memo
from .db import Note, StoredFile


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
            stream.pause()
            stream.clear()              # lets go of the file
        self._update()
