# sound_service.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The videos and recordings listened to in the background (see
`sound_check`): those just imported, one file at a time, in a thread that
only reads them. What is left to hear is remembered: a disk unplugged or
Carnet closed, it goes on the next time.

`Overview` says what this means for a project: which sounds have a
problem, whether another recording of the same moment is good, and what
the reporter decided."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterable
from datetime import datetime, timedelta
from gettext import gettext as _
from pathlib import Path

from gi.repository import GLib, GObject

from . import sound_check
from .db import AUDIO, VIDEO, Media, MediaSound
from .media import Cancelled
from .sound_check import Limits, Problem, Sound

NEAR = timedelta(days=1)        # clocks may disagree by some hours
SAME_CLOCK = 120                # seconds, when only the clocks are known
MOST_COMPARED = 200


def enabled(db) -> bool:
    """Sounds listened to after an import (Preferences › General)."""
    return db.get_setting('sound_check', '1') == '1'


def limits(db) -> Limits:
    """What the Preferences call a problem."""
    try:
        low = float(db.get_setting('sound_low')
                    or sound_check.LOW_LEVEL)
    except ValueError:
        low = sound_check.LOW_LEVEL
    return Limits(db.get_setting('sound_clipped', '1') == '1',
                  db.get_setting('sound_silent', '1') == '1', low)


def _moment(media: Media) -> datetime | None:
    try:
        found = datetime.fromisoformat(media.captured_at)
    except ValueError:
        return None
    return found.replace(tzinfo=None)


class Overview:
    """The sounds of a project, as known now."""

    def __init__(self, db, project_id: int,
                 media: Iterable[Media] | None = None):
        self.limits = limits(db)
        self.media = {m.uuid: m for m in (
            db.media(project_id) if media is None else media)
            if m.kind in (AUDIO, VIDEO)}
        self.records = {r.media_uuid: r for r in db.sounds(project_id)
                        if r.media_uuid in self.media}
        self.sounds = {uuid: sound_check.parse(record.content)
                       for uuid, record in self.records.items()}

    def sound(self, uuid: str) -> Sound | None:
        return self.sounds.get(uuid)

    def state(self, uuid: str) -> str:
        """What the reporter decided ('': nothing yet)."""
        record = self.records.get(uuid)
        return record.state if record is not None else ''

    def problems(self, uuid: str) -> list[Problem]:
        sound = self.sounds.get(uuid)
        return [] if sound is None else sound_check.problems(
            sound, self.media[uuid].category, self.limits)

    def others(self, uuid: str) -> list[tuple[Media, float, bool]]:
        """The other recordings of the same moment: (media, when it
        starts in this one, whether it is good wherever this one is
        not), the good ones and the most alike first."""
        sound = self.sounds.get(uuid)
        if sound is None:
            return []
        wrong = self.problems(uuid)
        found = []
        for other, offset, likeness in sound.matches:
            media, heard = self.media.get(other), self.sounds.get(other)
            if media is None or heard is None:
                continue
            good = bool(wrong) and all(sound_check.covers(
                problem, heard, offset, media.category, self.limits)
                for problem in wrong)
            found.append((not good, -likeness, media.rel_path,
                          (media, offset, good)))
        return [entry[-1] for entry in sorted(found, key=lambda e: e[:3])]

    def covered(self, uuid: str) -> bool:
        """Another recording is good wherever this one is not."""
        return any(good for _media, _offset, good in self.others(uuid))

    def by_clock(self, uuid: str) -> list[Media]:
        """What was recording at the time of the first problem according
        to the clocks alone, and does not sound the same."""
        sound, media = self.sounds.get(uuid), self.media.get(uuid)
        wrong = self.problems(uuid)
        start = _moment(media) if media is not None else None
        if sound is None or start is None or not wrong:
            return []
        matched = {other for other, _offset, _likeness in sound.matches}
        since = start + timedelta(seconds=wrong[0].spans[0][0] - SAME_CLOCK)
        until = start + timedelta(seconds=wrong[0].spans[0][1] + SAME_CLOCK)
        found = []
        for other in self.media.values():
            begins = _moment(other)
            if other.uuid == uuid or other.uuid in matched or \
                    begins is None or not other.duration:
                continue
            ends = begins + timedelta(seconds=other.duration)
            if begins < until and ends > since:
                found.append(other)
        return found

    def waiting(self) -> list[str]:
        """The sounds with a problem and no decision: those without
        another good recording first, then the worst, then by time."""
        found = []
        for uuid in self.sounds:
            wrong = self.problems(uuid)
            if wrong and not self.state(uuid):
                media = self.media[uuid]
                found.append((
                    self.covered(uuid),
                    sound_check.PROBLEMS.index(wrong[0].kind),
                    media.captured_at, media.rel_path, uuid))
        return [entry[-1] for entry in sorted(found)]


class SoundsService(GObject.Object):
    """`changed` (project uuid): something was heard, or decided."""

    __gsignals__ = {'changed': (GObject.SignalFlags.RUN_FIRST, None,
                                (str,))}

    def __init__(self, app):
        super().__init__()
        self.app = app
        self._running: str = ''         # the project being listened to
        self._again: dict[str, tuple] = {}
        self._stopped: set[str] = set()     # projects, for this session
        self.failed: set[str] = set()       # media that cannot be read

    def busy(self, project) -> bool:
        """Sounds of this project are being listened to, or about to."""
        return project.uuid == self._running or project.uuid in self._again

    # -- what is left to hear ---------------------------------------------

    def _key(self, project) -> str:
        return f'sounds_todo:{project.uuid}'

    def todo(self, project) -> list[str]:
        """The media (uuids) of a project still to be listened to."""
        try:
            found = json.loads(self.app.db.get_setting(
                self._key(project)) or '[]')
        except ValueError:
            found = []
        return [u for u in found if isinstance(u, str)] \
            if isinstance(found, list) else []

    def _set_todo(self, project, uuids: Iterable[str]) -> None:
        self.app.db.set_setting(self._key(project),
                                json.dumps(list(dict.fromkeys(uuids))))

    def ask(self, project, media: Iterable[Media]) -> None:
        """Remember to listen to these media (`scan` does it)."""
        wanted = [m.uuid for m in media if m.kind in (AUDIO, VIDEO)]
        if wanted:
            self.failed -= set(wanted)
            self._stopped.discard(project.uuid)
            self._set_todo(project, [*self.todo(project), *wanted])

    @staticmethod
    def ready() -> bool:
        return sound_check.available()

    def scan(self, project, items) -> None:
        """Listen to what is left to hear among `items`: (media, path) of
        the files on this computer."""
        if project.uuid in self._stopped or not self.ready():
            return
        wanted = self.todo(project)
        if not wanted:
            return
        if self._running:
            self._again[project.uuid] = (project, items)
            return
        db = self.app.db
        everything = {m.uuid: m for m in db.media(project.id)}
        kept = [u for u in wanted if u in everything]
        if kept != wanted:              # removed since
            self._set_todo(project, kept)
        paths = {m.uuid: path for m, path in items if path is not None}
        files = [(everything[u], Path(paths[u])) for u in kept
                 if u in paths]
        if files:
            self._listen(project, files, list(everything.values()))

    def _listen(self, project, files: list[tuple[Media, Path]],
                everything: list[Media]) -> None:
        db = self.app.db
        self._running = project.uuid
        stop = threading.Event()
        task = self.app.activity.add(
            _('Listening to the sounds of %s') % project.title, stop.set)
        # What they may be the same moment as.
        heard = {}
        for media in everything:
            if media.kind in (AUDIO, VIDEO) and len(heard) < MOST_COMPARED \
                    and any(self._near(media, new) for new, _p in files):
                levels = db.levels(media.uuid)
                if levels:
                    heard[media.uuid] = (media, levels)
        shapes: dict = {}

        def shape(uuid: str):
            if uuid not in shapes:
                shapes[uuid] = sound_check.shape(heard[uuid][1])
            return shapes[uuid]

        def matches(media: Media) -> list[tuple[str, float, float]]:
            found = []
            mine = shape(media.uuid)
            for other in list(heard):
                if mine is None or other == media.uuid or \
                        not self._near(media, heard[other][0]):
                    continue
                theirs = shape(other)
                same = sound_check.match(mine, theirs) \
                    if theirs is not None else None
                if same is not None:
                    found.append((other, *same))
            return found

        def work() -> None:
            for index, (media, path) in enumerate(files):
                if stop.is_set():
                    break
                # Asked here: a server that does not answer keeps only
                # this thread waiting. A file away stays to be heard.
                if not path.is_file():
                    continue

                def said(seconds: float, media=media, index=index) -> None:
                    part = min(1.0, seconds / media.duration) \
                        if media.duration else 0
                    GLib.idle_add(task.update, (index + part) / len(files),
                                  path.name)
                try:
                    sound, levels = sound_check.check(path, stop, said)
                    if levels:
                        shapes.pop(media.uuid, None)
                        heard[media.uuid] = (media, levels)
                        sound.matches = matches(media)
                except Cancelled:
                    break
                except Exception as failure:  # noqa: BLE001 a bad file
                    print(f'carnet: sound of {path}: {failure}')
                    GLib.idle_add(self._heard, project, media, None, b'')
                    continue
                GLib.idle_add(self._heard, project, media, sound, levels)
            GLib.idle_add(finished)

        def finished() -> bool:
            task.finish()
            self._running = ''
            if stop.is_set():           # asked again with « Sound checks »
                self._stopped.add(project.uuid)
                self._set_todo(project, [])
            self.emit('changed', project.uuid)
            if self._again:
                _uuid, (again, items) = self._again.popitem()
                self.scan(again, items)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def _near(one: Media, two: Media) -> bool:
        first, second = _moment(one), _moment(two)
        return first is None or second is None or \
            abs(first - second) <= NEAR

    def _heard(self, project, media: Media, sound: Sound | None,
               levels: bytes) -> bool:
        db = self.app.db
        self._set_todo(project, [u for u in self.todo(project)
                                 if u != media.uuid])
        if sound is None:
            self.failed.add(media.uuid)
        elif db.media_by_uuid(media.uuid) is not None:
            record = db.sound_of(media.uuid) or MediaSound(
                None, project.id, media.uuid)
            matches = sorted(sound.matches, key=lambda m: -m[2])
            sound.matches = matches[:sound_check.MAX_MATCHES]
            record.content = sound_check.dump(sound)
            db.save_sound(record, touch=False, stamp=True)
            db.set_levels(media.uuid, levels)
            for other, offset, likeness in sound.matches:
                self._tell_other(other, media.uuid, -offset, likeness)
        self.emit('changed', project.uuid)
        return GLib.SOURCE_REMOVE

    def _tell_other(self, uuid: str, new: str, offset: float,
                    likeness: float) -> None:
        """The other recording knows this one too."""
        db = self.app.db
        record = db.sound_of(uuid)
        if record is None:
            return
        theirs = sound_check.parse(record.content)
        theirs.matches = sorted(
            [m for m in theirs.matches if m[0] != new]
            + [(new, offset, likeness)],
            key=lambda m: -m[2])[:sound_check.MAX_MATCHES]
        content = sound_check.dump(theirs)
        if content != record.content:
            record.content = content
            db.save_sound(record, touch=False, stamp=True)

    # -- what the reporter decides ----------------------------------------

    def decide(self, project, uuid: str, state: str) -> None:
        """`state`: see `sound_check.STATES` ('' takes it back)."""
        record = self.app.db.sound_of(uuid)
        if record is not None and record.state != state:
            record.state = state
            self.app.db.save_sound(record)
            self.emit('changed', project.uuid)
