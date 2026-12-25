# faces_service.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The faces of the photos found in the background (see `faces`): one
project at a time, in a thread that only reads the pictures; what it
finds is saved in the main thread."""

from __future__ import annotations

import threading
from gettext import gettext as _

from gi.repository import GLib, GObject

from . import faces
from .db import PHOTO, MediaFaces
from .media import is_raw


def enabled(db) -> bool:
    """Faces looked for on this computer (Preferences › AI models)."""
    return db.get_setting('faces', '1') == '1'


class FacesService(GObject.Object):
    """`changed` (project uuid): faces were found or named."""

    __gsignals__ = {'changed': (GObject.SignalFlags.RUN_FIRST, None,
                                (str,))}

    def __init__(self, app):
        super().__init__()
        self.app = app
        self._running: str | None = None
        self._stop: threading.Event | None = None
        self._again: dict[str, tuple] = {}

    @property
    def folder(self):
        return self.app.transcriber.models_folder

    def ready(self) -> bool:
        return enabled(self.app.db) and faces.ready(self.folder)

    def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()

    # -- looking at the photos -----------------------------------------

    def scan(self, project, items) -> None:
        """Look for the faces of the photos not looked at yet (`items`:
        (media, path) of the files on this computer)."""
        if not self.ready():
            return
        if self._running is not None:
            self._again[project.uuid] = (project, items)
            return
        db = self.app.db
        done = {r.media_uuid for r in db.all_faces(project.id)
                if r.model == faces.MODEL_ID}
        todo = [(m.uuid, path, is_raw(path)) for m, path in items
                if m.kind == PHOTO and path is not None
                and m.uuid not in done]
        if not todo:
            return
        self._running = project.uuid
        stop = self._stop = threading.Event()
        task = self.app.activity.add(
            _('Finding the faces in %s') % project.title, stop.set)
        folder = self.folder

        def work() -> None:
            error = ''
            try:
                finder = faces.Finder(folder)
            except Exception as failure:  # noqa: BLE001 cv2.error, OSError
                finder, error = None, str(failure)
            for index, (uuid, path, raw) in enumerate(todo):
                if finder is None or stop.is_set():
                    break
                try:
                    found = finder.scan(path, raw)
                except Exception as failure:  # noqa: BLE001 a bad file
                    print(f'carnet: faces of {path}: {failure}')
                    found = None
                if found is not None:
                    GLib.idle_add(self._found, project, uuid, found)
                GLib.idle_add(task.update, (index + 1) / len(todo), '')
            GLib.idle_add(self._finished, project, task, error)

        threading.Thread(target=work, daemon=True).start()

    def _found(self, project, media_uuid: str, found: list) -> bool:
        db = self.app.db
        people = self._people_of(media_uuid)
        record = db.faces_of(media_uuid)
        if record is not None:
            # Who was said before (on another computer) is kept.
            previous = faces.parse(record.faces)
            for face in found:
                twin = _same_place(face, previous)
                if twin is not None:
                    face.person, face.how = twin.person, twin.how
                    face.rejected = twin.rejected
        else:
            record = MediaFaces(None, project.id, media_uuid)
        faces.learn(found, people)
        record.faces = faces.dump(found)
        record.model = faces.MODEL_ID
        # Looked at, not changed by the reporter: the project's time
        # stays, the record's is new (the others take it).
        db.save_faces(record, touch=False, stamp=True)
        return GLib.SOURCE_REMOVE

    def _finished(self, project, task, error: str) -> bool:
        task.finish()
        self._running = None
        self._stop = None
        if error:
            print(f'carnet: cannot look for faces: {error}')
        self.emit('changed', project.uuid)
        if self._again:
            uuid, (again, items) = self._again.popitem()
            self.scan(again, items)
        return GLib.SOURCE_REMOVE

    def _people_of(self, media_uuid: str) -> list[str]:
        """The uuids of the people named on a media."""
        db = self.app.db
        row = db.conn.execute(
            'SELECT p.uuid FROM media_people l '
            'JOIN media m ON m.id = l.media_id '
            'JOIN people p ON p.id = l.person_id WHERE m.uuid = ?',
            (media_uuid,)).fetchall()
        return [r['uuid'] for r in row]

    # -- who is who ------------------------------------------------------

    def people_changed(self, project, media_uuids) -> None:
        """The people named on some photos changed: a lone face is
        theirs, one learnt for someone no longer named is not."""
        db = self.app.db
        changed = False
        for uuid in media_uuids:
            record = db.faces_of(uuid)
            if record is None:
                continue
            found = faces.parse(record.faces)
            people = self._people_of(uuid)
            if faces.forget_untagged(found, people) | faces.learn(found,
                                                                  people):
                record.faces = faces.dump(found)
                db.save_faces(record, touch=False, stamp=True)
                changed = True
        if changed:
            self.emit('changed', project.uuid)

    def known(self) -> dict[str, list]:
        """Every person's known signatures, from every project: someone
        met on another reportage is recognised too."""
        return faces.samples([faces.parse(r.faces)
                              for r in self.app.db.all_faces()])

    def name(self, project, media_uuid: str, index: int,
             person: str) -> None:
        """The reporter says who a face is (`person`: a uuid; '': nobody
        known)."""
        db = self.app.db
        record = db.faces_of(media_uuid)
        if record is None:
            return
        found = faces.parse(record.faces)
        if not 0 <= index < len(found):
            return
        face = found[index]
        if person == '':
            face.person, face.how = '', ''
        else:
            for other in found:         # one face per person
                if other is not face and other.person == person:
                    other.person, other.how = '', ''
            face.person, face.how = person, faces.CONFIRMED
            if person in face.rejected:
                face.rejected.remove(person)
        record.faces = faces.dump(found)
        db.save_faces(record)
        self.emit('changed', project.uuid)

    def reject(self, project, media_uuid: str, index: int,
               person: str) -> None:
        """Not them: never suggested again for this face."""
        db = self.app.db
        record = db.faces_of(media_uuid)
        if record is None:
            return
        found = faces.parse(record.faces)
        if not 0 <= index < len(found):
            return
        face = found[index]
        if person not in face.rejected:
            face.rejected.append(person)
        if face.person == person:
            face.person, face.how = '', ''
        record.faces = faces.dump(found)
        db.save_faces(record)
        self.emit('changed', project.uuid)

    # -- a person's face ------------------------------------------------

    def faces_of_person(self, person_uuid: str) -> list[tuple]:
        """(media, face) of every photo where the person's face is known,
        the best rated first, then the largest face; never a veiled
        photo, shown nowhere unasked."""
        db = self.app.db
        found = []
        for record in db.all_faces():
            for face in faces.parse(record.faces):
                if face.person == person_uuid:
                    media = db.media_by_uuid(record.media_uuid)
                    if media is not None and media.rating >= 0 and \
                            not media.veiled and not media.is_note:
                        found.append((media, face))
                    break
        found.sort(key=lambda pair: (-pair[0].rating, -pair[1].px))
        return found

    def avatar_of(self, person) -> tuple | None:
        """The (media, face) whose face is a person's picture: the one
        chosen, else the best rated photo where they are known."""
        found = self.faces_of_person(person['uuid'])
        chosen = [pair for pair in found
                  if pair[0].uuid == person['avatar']]
        return (chosen or found or [None])[0]

    def face_file(self, window, media, face, done) -> None:
        """`done(path or None)` with the face cut from the photo (kept
        with the thumbnails of this computer), in the main thread."""
        folder = window.thumbnails_dir / 'faces'
        x, y, w, _h = face.box
        cached = folder / (f'{media.uuid}-{round(x * 1e4)}-'
                           f'{round(y * 1e4)}-{round(w * 1e4)}.jpg')
        if cached.is_file():
            done(cached)
            return
        db = self.app.db
        project = db.get_project(media.project_id)
        if project is None or not faces.available():
            done(None)
            return
        path = db.locate(media, db.kind_roots(project.uuid),
                         db.media_paths([media]))
        if path is None or not path.is_file():
            done(None)
            return
        raw = is_raw(path)

        def work() -> None:
            made = None
            try:
                data = faces.crop(path, raw, face.box)
                if data is not None:
                    folder.mkdir(parents=True, exist_ok=True)
                    cached.write_bytes(data)
                    made = cached
            except Exception as error:  # noqa: BLE001 cv2.error, OSError
                print(f'carnet: face of {path}: {error}')
            GLib.idle_add(lambda: done(made) and False)

        threading.Thread(target=work, daemon=True).start()


def _same_place(face, others):
    """The face of an earlier look at the same photo (same place)."""
    x, y, w, h = face.box
    for other in others:
        ox, oy, ow, oh = other.box
        if abs(x + w / 2 - ox - ow / 2) < w / 2 and \
                abs(y + h / 2 - oy - oh / 2) < h / 2:
            return other
    return None
