# memo_pane.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Recording a voice memo (see `voice_memo`), in the Notes: it starts at
once; once stopped, the memo is kept in Files and has a note of its own
at once, written down in the background (the activity centre shows it)."""

from __future__ import annotations

import tempfile
import threading
from collections import deque
from collections.abc import Callable
from datetime import datetime
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, GLib, Gtk

from . import roles, speakers, transcription, voice_memo
from .dates import format_day
from .db import Note
from .files_store import add_file
from .richtext import MARKDOWN


# How many people speak: the choices, and what `speakers` is told (0: it
# counts them; 1: nobody to tell apart).
VOICES = (('1', 1), ('2', 2), ('3', 3), ('4+', 0))


class LevelWave(Gtk.DrawingArea):
    """What the microphone heard in the last seconds, the latest on the
    right."""

    def __init__(self, bars: int = 72):
        super().__init__(content_width=bars * 6, content_height=64,
                         halign=Gtk.Align.CENTER,
                         css_classes=['memo-recording'])
        self._levels = deque([0.0] * bars, maxlen=bars)
        self.set_draw_func(self._draw)

    def add(self, level: float) -> None:
        self._levels.append(level)
        self.queue_draw()

    def _draw(self, _area, cr, width: int, height: int) -> None:
        colour = self.get_color()
        cr.set_source_rgba(colour.red, colour.green, colour.blue, 1)
        step = width / len(self._levels)
        for index, level in enumerate(self._levels):
            tall = max(4, level * height)
            cr.rectangle(index * step, (height - tall) / 2, 3, tall)
        cr.fill()


class MemoPane(Gtk.Box):
    """The microphone open: time, level, Stop and Discard. `ended` is
    called once with the memo's note, or None when nothing is kept."""

    def __init__(self, window, ended: Callable[[Note | None], None]):
        super().__init__(orientation=Gtk.Orientation.VERTICAL,
                         css_classes=['note-pane'])
        self.window = window
        self.project = window.project
        self._ended: Callable | None = ended
        self.started = datetime.now()
        self.recorder: voice_memo.Recorder | None = None
        self.problem = ''
        self._stopping = False
        self._tick = 0
        when = Gtk.Label(
            label=f'{format_day(self.started.date())} · '
                  f'{self.started:%H:%M}',
            xalign=0, hexpand=True, css_classes=['dim-label'])
        discard = Gtk.Button(icon_name='user-trash-symbolic',
                             tooltip_text=_('Discard'),
                             css_classes=['flat', 'dim-label'])
        discard.connect('clicked', lambda _b: self.discard())
        top = Gtk.Box()
        top.append(when)
        top.append(discard)
        self.time = Gtk.Label(label='0:00', css_classes=['memo-time',
                                                         'numeric'])
        self.wave = LevelWave()
        self.state = Gtk.Label(visible=False, wrap=True,
                               css_classes=['dim-label'])
        self.button = Gtk.Button(
            child=Gtk.Image(icon_name='media-playback-stop-symbolic',
                            pixel_size=26),
            tooltip_text=_('Stop'), halign=Gtk.Align.CENTER,
            css_classes=['circular', 'destructive-action', 'mic-button'])
        self.button.connect('clicked', lambda _b: self.stop())
        stage = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=32,
                        valign=Gtk.Align.CENTER, vexpand=True)
        for widget in (self.time, self.wave, self.state, self.button):
            stage.append(widget)
        self.voices = Adw.ToggleGroup()
        for label, _count in VOICES:
            self.voices.add(Adw.Toggle(name=label, label=label))
        self.voices.set_active_name('1')
        people = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        people.append(Gtk.Label(label=_('People speaking'),
                                css_classes=['dim-label']))
        people.append(self.voices)
        missing = window.get_application().transcriber.speakers_ready()
        people.set_sensitive(not missing)
        people.set_tooltip_text(missing or None)
        for widget in (top, stage, people):
            self.append(widget)
        self.temp = Path(tempfile.mkstemp(
            suffix='.ogg', prefix='carnet-memo-',
            dir=GLib.get_user_cache_dir())[1])
        try:
            self.recorder = voice_memo.Recorder(self.temp, self._on_level)
            self.recorder.start()
        except voice_memo.RecordingError as error:
            self.recorder = None
            self.temp.unlink(missing_ok=True)
            self.problem = str(error)
            return
        self._tick = GLib.timeout_add(250, self._show_time)

    @property
    def length(self) -> str:
        return voice_memo.length_text(
            self.recorder.seconds if self.recorder is not None else 0)

    def _show_time(self) -> bool:
        if self.recorder is None:
            self._tick = 0
            return GLib.SOURCE_REMOVE
        self.time.set_label(self.length)
        self.window.notes.show_live()
        return GLib.SOURCE_CONTINUE

    def _on_level(self, value: float) -> None:
        if value < 0:
            self._say(_('The microphone stopped'))
            return
        self.wave.add(value)

    def _say(self, text: str) -> None:
        self.state.set_label(text)
        self.state.set_visible(True)

    def _end(self, note: Note | None) -> None:
        if self._tick:
            GLib.source_remove(self._tick)
            self._tick = 0
        self.recorder = None
        ended, self._ended = self._ended, None
        if ended is not None:
            ended(note)

    def discard(self) -> None:
        if self.recorder is not None and not self._stopping:
            self.recorder.cancel()
            self._end(None)

    def stop(self) -> None:
        recorder = self.recorder
        if recorder is None or self._stopping:
            return
        self._stopping = True
        seconds = recorder.seconds
        self.button.set_sensitive(False)

        def finished(error: str) -> None:
            note = None
            if error:
                self.temp.unlink(missing_ok=True)
                self.window.toast(_('The memo could not be recorded: %s')
                                  % error)
            else:
                note = keep_memo(
                    self.window, self.project, self.temp, self.started,
                    seconds, dict(VOICES)[self.voices.get_active_name()])
            self._end(note)

        recorder.stop(finished)


def who_speaks(path: Path, models: Path, voices: int, parts: list,
               stop: threading.Event, work_dir: Path) -> str:
    """The memo with its speakers; '' if they cannot be told apart: what
    was said is kept all the same."""
    try:
        turns = speakers.diarize(path, models, voices, stop, work_dir)
    except transcription.TranscriptionError:
        return ''
    return voice_memo.conversation(parts, speakers.assign(parts, turns))


def keep_memo(window, project, sound: Path, started: datetime,
              seconds: float, voices: int = 1) -> Note:
    """Into Files, with a note of its own, then written down there (in
    the background), a line for each turn when several people speak
    (`voices`: how many, 0 when unknown)."""
    db = window.db
    app = window.get_application()
    try:
        stored = add_file(db, project, sound, roles.VOICE,
                          voice_memo.file_name(started))
    finally:
        sound.unlink(missing_ok=True)
    window.files.refresh()
    path = db.stored_path(stored)
    # At once: a memo is never lost for want of being written down.
    first = voice_memo.head(started, seconds)
    note = db.save_note(Note(
        None, project.id, started.date().isoformat(), _('Voice memo'),
        first, body_format=MARKDOWN, role=roles.VOICE))
    title = note.title
    service = app.transcriber
    problem = service.ready()
    stop = threading.Event()
    task = app.activity.add(_('Writing down a voice memo'), stop.set)
    window.notes.writing.add(note.uuid)

    # Read here: the database stays in this thread.
    model, language, work_dir = (service.model(), service.language,
                                 service.data_dir)
    models = service.models_folder

    def work() -> None:
        text, error = '', problem
        if not error and path is not None:
            try:
                _language, parts = transcription.transcribe(
                    path, model, language,
                    lambda f: GLib.idle_add(task.update, f), stop,
                    work_dir)
                text = ' '.join(t.strip() for _s, _e, t in parts).strip()
                heard.append(text)
                if voices != 1 and text:
                    GLib.idle_add(task.update, 1.0,
                                  _('Recognising the speakers…'))
                    text = who_speaks(path, models, voices, parts, stop,
                                      work_dir) or text
            except transcription.TranscriptionError as failure:
                error = str(failure)
            except Exception as failure:  # noqa: BLE001 - always finish
                error = str(failure)
        GLib.idle_add(done, text, error)

    heard: list[str] = []           # without who speaks: the title

    def done(text: str, error: str) -> bool:
        task.finish()
        window.notes.writing.discard(note.uuid)
        still = window.get_application() is not None    # not closed
        if still:
            window.notes.flush()
        # As it is now: deleted, named or written in meanwhile.
        fresh = db.record_by_uuid(Note, 'notes', note.uuid)
        if fresh is None:
            return GLib.SOURCE_REMOVE
        said = voice_memo.entry(started, seconds, text, error)
        fresh.body = voice_memo.add_to_body(
            said, fresh.body.strip().removeprefix(first).strip())
        if fresh.title == title and heard:
            fresh.title = voice_memo.title(heard[0]) or title
        db.save_note(fresh)
        if still:
            window.notes.refresh()
        return GLib.SOURCE_REMOVE

    threading.Thread(target=work, daemon=True).start()
    return note
