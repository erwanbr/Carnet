# memo_dialog.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Recording a voice memo (see `voice_memo`): it starts at once; once
stopped, the memo is kept in Files and written down in the day's note,
in the background (the activity centre shows it)."""

from __future__ import annotations

import tempfile
import threading
from datetime import date, datetime
from gettext import gettext as _
from pathlib import Path

from gi.repository import Adw, GLib, Gtk

from . import roles, speakers, transcription, voice_memo
from .db import Note
from .files_store import add_file
from .richtext import MARKDOWN


# How many people speak: the choices, and what `speakers` is told (0: it
# counts them; 1: nobody to tell apart).
VOICES = (('1', 1), ('2', 2), ('3', 3), ('4+', 0))


class MemoDialog(Adw.Dialog):
    """The microphone open: time, level, Stop and keep, Discard."""

    def __init__(self, window):
        super().__init__(title=_('Voice memo'), content_width=360)
        self.window = window
        self.started = datetime.now()
        self.recorder: voice_memo.Recorder | None = None
        self._tick = 0
        self.time = Gtk.Label(label='0:00',
                              css_classes=['title-1', 'numeric'])
        self.level = Gtk.LevelBar(min_value=0, max_value=1,
                                  width_request=220,
                                  halign=Gtk.Align.CENTER)
        self.state = Gtk.Label(label=_('Recording…'),
                               css_classes=['dim-label'])
        self.voices = Adw.ToggleGroup(halign=Gtk.Align.CENTER)
        for label, _count in VOICES:
            self.voices.add(Adw.Toggle(name=label, label=label))
        self.voices.set_active_name('1')
        people = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER, margin_top=6)
        people.append(Gtk.Label(label=_('People speaking')))
        people.append(self.voices)
        missing = window.get_application().transcriber.speakers_ready()
        people.set_sensitive(not missing)
        hint = Gtk.Label(label=missing, visible=bool(missing), wrap=True,
                         justify=Gtk.Justification.CENTER,
                         css_classes=['dim-label', 'caption'])
        keep = Gtk.Button(label=_('Stop and keep'),
                          css_classes=['suggested-action', 'pill'])
        keep.connect('clicked', lambda _b: self._stop())
        discard = Gtk.Button(label=_('Discard'), css_classes=['pill'])
        discard.connect('clicked', lambda _b: self._discard())
        buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER,
                          margin_top=12)
        buttons.append(discard)
        buttons.append(keep)
        self.keep = keep
        dot = Gtk.Image(icon_name='media-record-symbolic', pixel_size=48,
                        css_classes=['memo-recording'])
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=18, margin_bottom=24, margin_start=24,
                      margin_end=24)
        for widget in (dot, self.time, self.level, self.state, people, hint,
                       buttons):
            box.append(widget)
        view = Adw.ToolbarView(content=box)
        view.add_top_bar(Adw.HeaderBar(show_end_title_buttons=False))
        self.set_child(view)
        self.set_can_close(False)       # Discard or keep, not lost
        self.connect('close-attempt', lambda _d: self._discard())
        self.temp = Path(tempfile.mkstemp(
            suffix='.ogg', prefix='carnet-memo-',
            dir=GLib.get_user_cache_dir())[1])
        try:
            self.recorder = voice_memo.Recorder(self.temp, self._on_level)
            self.recorder.start()
        except voice_memo.RecordingError as error:
            self.state.set_label(str(error))
            self.keep.set_sensitive(False)
            return
        self._tick = GLib.timeout_add(250, self._show_time)

    def _show_time(self) -> bool:
        if self.recorder is None:
            return GLib.SOURCE_REMOVE
        self.time.set_label(voice_memo.length_text(self.recorder.seconds))
        return GLib.SOURCE_CONTINUE

    def _on_level(self, value: float) -> None:
        if value < 0:
            self.state.set_label(_('The microphone stopped'))
            return
        self.level.set_value(value)

    def _discard(self) -> None:
        if self._tick:
            GLib.source_remove(self._tick)
            self._tick = 0
        if self.recorder is not None:
            self.recorder.cancel()
            self.recorder = None
        self.temp.unlink(missing_ok=True)
        self.force_close()

    def _stop(self) -> None:
        recorder = self.recorder
        if recorder is None:
            return
        seconds = recorder.seconds
        self.keep.set_sensitive(False)
        self.state.set_label(_('Saving…'))
        if self._tick:
            GLib.source_remove(self._tick)
            self._tick = 0

        def finished(error: str) -> None:
            self.recorder = None
            if error:
                self.temp.unlink(missing_ok=True)
                self.window.toast(_('The memo could not be recorded: %s')
                                  % error)
            else:
                keep_memo(self.window, self.temp, self.started, seconds,
                          dict(VOICES)[self.voices.get_active_name()])
            self.force_close()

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


def keep_memo(window, sound: Path, started: datetime,
              seconds: float, voices: int = 1) -> None:
    """Into Files, then written down in the day's note (in the
    background), a line for each turn when several people speak
    (`voices`: how many, 0 when unknown)."""
    db, project = window.db, window.project
    app = window.get_application()
    try:
        stored = add_file(db, project, sound, roles.VOICE,
                          voice_memo.file_name(started))
    finally:
        sound.unlink(missing_ok=True)
    window.files.refresh()
    path = db.stored_path(stored)
    service = app.transcriber
    problem = service.ready()
    stop = threading.Event()
    task = app.activity.add(_('Writing down a voice memo'), stop.set)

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

    def done(text: str, error: str) -> bool:
        task.finish()
        day = date.today().isoformat()
        if window.project.id != project.id:
            return GLib.SOURCE_REMOVE
        note = roles.note_of(db, project.id, day, roles.VOICE)
        memo = voice_memo.entry(started, seconds, text, error)
        if note is None:
            note = Note(None, project.id, day,
                        roles.note_title(roles.VOICE), memo,
                        body_format=MARKDOWN, role=roles.VOICE)
        else:
            note.body = voice_memo.add_to_body(note.body, memo)
        note = db.save_note(note)
        window.notes.refresh(select_id=note.id)
        window.toast(_('Voice memo written down in the notes') if text
                     else _('Voice memo kept in Files'))
        return GLib.SOURCE_REMOVE

    threading.Thread(target=work, daemon=True).start()
