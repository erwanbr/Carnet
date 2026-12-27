# notes_service.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The photos that are notes, found and read in the background (see
`photo_notes`): one project at a time, in a thread that only reads the
pictures. What it finds waits for the reporter to check it; nobody is
named by it."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from gettext import gettext as _
from pathlib import Path

from gi.repository import GLib, GObject

from . import caption_suggest, faces, photo_notes, transcription
from .db import FOUND, PHOTO
from .media import Cancelled, is_raw
from .transcription import TranscriptionError


def enabled(db) -> bool:
    """Notes looked for on this computer (Preferences › AI models)."""
    return db.get_setting('photo_notes', '1') == '1'


class NotesService(GObject.Object):
    """`found` (project uuid): names were read in photos."""

    __gsignals__ = {'found': (GObject.SignalFlags.RUN_FIRST, None, (str,))}

    def __init__(self, app):
        super().__init__()
        self.app = app
        self._running = False
        self._again: dict[str, tuple] = {}
        self._stopped: set[str] = set()     # projects, for this session

    @property
    def folder(self) -> Path:
        return self.app.transcriber.models_folder

    def _reader(self) -> tuple[Path | None, Path | None]:
        """Gemma, and what lets it see."""
        vision = caption_suggest.MMPROJ
        return (self.app.transcriber.translation_model(),
                transcription.model_path(self.folder, vision.name,
                                         vision.magic))

    def can_read(self) -> bool:
        return faces.available() and photo_notes.reader_ready(
            *self._reader())

    def ready(self) -> bool:
        return enabled(self.app.db) and photo_notes.ready(self.folder) \
            and self.can_read()

    # -- looking at the photos --------------------------------------------

    def scan(self, project, items) -> None:
        """Look for notes among the photos not looked at yet (`items`:
        (media, path) of the files on this computer)."""
        if project.uuid in self._stopped or not self.ready():
            return
        if self._running:
            self._again[project.uuid] = (project, items)
            return
        db = self.app.db
        key = f'notes_looked:{project.uuid}'
        try:
            looked = json.loads(db.get_setting(key) or '[]')
        except ValueError:
            looked = []
        looked = set(looked) if isinstance(looked, list) else set()
        todo = [(m.uuid, path) for m, path in items
                if m.kind == PHOTO and not m.note and not m.veiled
                and path is not None and m.uuid not in looked]
        if not todo:
            return
        self._running = True
        stop = threading.Event()
        task = self.app.activity.add(
            _('Looking for photographed notes in %s') % project.title,
            stop.set)
        folder, reader = self.folder, self._reader()
        work_dir = self.app.transcriber.data_dir

        def look(finder, uuid: str, path: Path) -> None:
            image = faces.load_image(path, is_raw(path))
            if image is None:
                return
            lines = finder.lines(image)
            if photo_notes.looks_like_note(lines):
                with transcription.in_background():
                    names = photo_notes.read_names(image, lines, *reader,
                                                   stop, work_dir)
                if names:
                    GLib.idle_add(self._found, project, uuid,
                                  photo_notes.Read(names, lines))

        def work() -> None:
            try:
                finder = photo_notes.Finder(folder)
            except Exception as failure:  # noqa: BLE001 cv2.error, OSError
                print(f'carnet: cannot look for notes: {failure}')
                finder = None
            for index, (uuid, path) in enumerate(todo):
                if finder is None or stop.is_set():
                    break
                try:
                    look(finder, uuid, path)
                except Cancelled:
                    break
                except TranscriptionError as failure:
                    # Gemma itself fails: tried again another time.
                    print(f'carnet: notes cannot be read: {failure}')
                    break
                except Exception as failure:  # noqa: BLE001 a bad file
                    print(f'carnet: notes of {path}: {failure}')
                GLib.idle_add(looked_at, uuid, (index + 1) / len(todo))
            GLib.idle_add(finished)

        def looked_at(uuid: str, fraction: float) -> bool:
            # Noted at once: Carnet closed meanwhile does not begin again.
            looked.add(uuid)
            db.set_setting(key, json.dumps(sorted(looked)))
            task.update(fraction, '')
            return GLib.SOURCE_REMOVE

        def finished() -> bool:
            task.finish()
            self._running = False
            if stop.is_set():
                self._stopped.add(project.uuid)
            if self._again:
                _uuid, (again, others) = self._again.popitem()
                self.scan(again, others)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _found(self, project, uuid: str, read: photo_notes.Read) -> bool:
        db = self.app.db
        media = db.media_by_uuid(uuid)
        if media is not None and not media.note:
            media.note, media.note_read = FOUND, photo_notes.dump(read)
            db.save_media([media])
            self.emit('found', project.uuid)
        return GLib.SOURCE_REMOVE

    # -- one photo, on request --------------------------------------------

    def read(self, path: Path,
             done: Callable[[photo_notes.Read, str], None],
             ) -> threading.Event:
        """Read one photo; `done(read, error)` in the main thread. Setting
        the event returned stops it."""
        stop = threading.Event()
        folder, reader = self.folder, self._reader()
        can_find, can_read = photo_notes.ready(folder), self.can_read()
        work_dir = self.app.transcriber.data_dir
        task = self.app.activity.add(_('Reading %s') % path.name, stop.set)
        task.update(-1, '')

        def work() -> None:
            read, error = photo_notes.Read(), ''
            try:
                image = faces.load_image(path, is_raw(path)) \
                    if faces.available() else None
                if image is not None and can_find:
                    read.lines = photo_notes.Finder(folder).lines(image)
                # No writing found: Gemma would make names up.
                if image is not None and can_read and \
                        (read.lines or not can_find):
                    read.names = photo_notes.read_names(
                        image, read.lines, *reader, stop, work_dir)
            except Cancelled:
                error = _('Stopped')
            except Exception as failure:  # noqa: BLE001 cv2.error, OSError
                error = str(failure)
            GLib.idle_add(finished, read, error)

        def finished(read, error: str) -> bool:
            task.finish()
            done(read, error)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()
        return stop
