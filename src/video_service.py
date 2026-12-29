# video_service.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The videos of a project, each checked once in the background
(`video_check`). What was found is kept on this computer: it is about the
files here. What the reporter decides of it goes to the others."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterable
from gettext import gettext as _
from pathlib import Path

from gi.repository import GLib, GObject

from . import video_check, video_look
from .db import VIDEO, Media, MediaVideo
from .media import Cancelled, duration_text
from .video_check import CUT, SEEN, UNREADABLE, Video

FINE = 'fine'                   # `MediaVideo.state`
EDIT_RATES = ('23.976', '24', '25', '29.97', '30', '50', '59.94', '60')


def enabled(db) -> bool:
    """Videos checked (Preferences › General)."""
    return db.get_setting('video_check', '1') == '1'


def edit_rate(db) -> float:
    """The rate the reporter edits at (Preferences › General; 0: that of
    most videos of the project)."""
    found = db.get_setting('edit_rate')
    return float(found) if found in EDIT_RATES else 0.0


def edit_rate_name(rate: str) -> str:
    """One of `EDIT_RATES`, and what it is used for."""
    return _('%(rate)s fps · %(use)s') % {'rate': rate, 'use': {
        '23.976': _('NTSC film'), '24': _('Cinema'),
        '25': _('PAL, Europe'), '29.97': _('NTSC, US'),
        '30': _('Web, phones'), '50': _('PAL, sport'),
        '59.94': _('NTSC, sport'), '60': _('Web, sport')}[rate]}


def problem_name(video: Video) -> str:
    return _('Cut short') if video.state == CUT else _('Unreadable')


def look_name(kind: str) -> str:
    """What is wrong in the pictures of a video (`video_look`)."""
    return {video_look.BLACK: _('Black picture'),
            video_look.BLOWN: _('Blown out'),
            video_look.BLURRED: _('Out of focus'),
            video_look.BROKEN: _('Damaged pictures')}[kind]


def look_text(video: Video, kind: str) -> str:
    """'0:30 to 1:10, 4:00 to 5:20', or that it is so all along."""
    spans = [(start, end) for name, start, end in video.looks or ()
             if name == kind]
    if spans == [(0.0, round(video.duration, 1))]:
        return _('All along')
    text = ', '.join(_('%(start)s to %(end)s') % {
        'start': duration_text(start), 'end': duration_text(end)}
        for start, end in spans[:3])
    return f'{text}…' if len(spans) > 3 else text


def looks_wrong(video: Video) -> list[str]:
    """The kinds of problems of its pictures, the worst first."""
    kinds = {kind for kind, _start, _end in video.looks or ()}
    return [kind for kind in (video_look.BROKEN, video_look.BLACK,
                              video_look.BLOWN, video_look.BLURRED)
            if kind in kinds]


def explain(video: Video, kind: str = VIDEO) -> str:
    """What is wrong with a damaged video, or photo."""
    if video.state != CUT:
        return _('Cannot be read')
    if kind != VIDEO:
        return _('Cut short')
    if not video.stops:
        return _('Stops before its end')
    return _('Stops at %(stop)s of %(length)s') % {
        'stop': duration_text(video.stops),
        'length': duration_text(video.duration)}


class VideosService(GObject.Object):
    """`changed` (project uuid): a video was checked."""

    __gsignals__ = {'changed': (GObject.SignalFlags.RUN_FIRST, None,
                                (str,))}

    KIND = VIDEO
    KEY = 'videos'                  # of the setting they are kept in
    AT_ONCE = 1                     # how many are told together
    LOOKS = True                    # its pictures are looked at too

    def __init__(self, app):
        super().__init__()
        self.app = app
        self._running = ''              # the project being looked at
        self._again: dict[str, tuple] = {}
        self._stopped: set[str] = set()     # projects, for this session
        self.failed: set[str] = set()      # media, for this session

    @staticmethod
    def ready() -> bool:
        return video_check.available()

    def wanted(self) -> bool:
        return enabled(self.app.db)

    @staticmethod
    def title(project) -> str:
        return _('Checking the videos of %s') % project.title

    @staticmethod
    def look(path: Path, stop: threading.Event) -> Video:
        return video_check.check(path, stop)

    # How what is found is kept (`exposure_service` has its own).
    parse = staticmethod(video_check.parse)
    dump = staticmethod(video_check.dump)

    def busy(self, project) -> bool:
        return project.uuid == self._running or project.uuid in self._again

    # -- what is known ----------------------------------------------------

    def _key(self, project) -> str:
        return f'{self.KEY}:{project.uuid}'

    def _kept(self, project) -> dict:
        """uuid -> what was found, None if it is still to be checked."""
        try:
            found = json.loads(self.app.db.get_setting(self._key(project))
                               or '{}')
        except ValueError:
            return {}
        return found if isinstance(found, dict) else {}

    def _keep(self, project, kept: dict) -> None:
        self.app.db.set_setting(self._key(project), json.dumps(kept))

    def found(self, project) -> dict[str, Video]:
        """The videos checked (uuid -> what was found)."""
        videos = {uuid: self.parse(data)
                  for uuid, data in self._kept(project).items()
                  if data is not None}
        return {uuid: v for uuid, v in videos.items() if v is not None}

    def todo(self, project) -> list[str]:
        """Those to check, or whose pictures are still to be looked at."""
        looks = self.LOOKS and video_look.available()
        return [uuid for uuid, data in self._kept(project).items()
                if data is None or (looks and data.get('looks') is None
                                    and data.get('state') != UNREADABLE)]

    # -- what the reporter decides ----------------------------------------

    def fine(self, project) -> set[str]:
        """The videos said to be fine as they are, here or on
        another computer. One whose copy here is damaged further is to be
        checked."""
        found = self.found(project)
        return {r.media_uuid for r in self.app.db.videos(project.id)
                if r.state == FINE and (
                    r.media_uuid not in found or video_check.accepted(
                        found[r.media_uuid], r.damage, r.stops))}

    def decide(self, project, uuid: str, fine: bool) -> None:
        """For every computer."""
        self.decide_all(project, [uuid], fine)

    def decide_all(self, project, uuids: Iterable[str], fine: bool) -> None:
        now, found = self.fine(project), self.found(project)
        uuids = [uuid for uuid in uuids if fine != (uuid in now)]
        for uuid in uuids:
            video = found.get(uuid)
            damaged = video is not None and video.damaged
            self.app.db.save_video(MediaVideo(
                None, project.id, uuid, FINE if fine else '',
                video.state if damaged else
                SEEN if fine and video is not None and video.looks else '',
                video.stops if damaged else 0.0))
        if uuids:
            self.emit('changed', project.uuid)

    # -- checking ---------------------------------------------------------

    def ask(self, project, media: Iterable[Media]) -> None:
        """Remember to check these media (`scan` does it)."""
        wanted = {m.uuid: None for m in media if m.kind == self.KIND}
        if wanted:
            self._stopped.discard(project.uuid)
            self._keep(project, {**self._kept(project), **wanted})

    def ask_unknown(self, project, media: Iterable[Media]) -> None:
        """Remember to check those never checked: imported by an earlier
        Carnet, or on another computer."""
        kept = self._kept(project)
        wanted = {m.uuid: None for m in media if m.kind == self.KIND
                  and m.uuid not in kept and m.uuid not in self.failed}
        if wanted and project.uuid not in self._stopped:
            self._keep(project, {**kept, **wanted})

    def scan(self, project, items: Iterable[tuple[Media, Path]]) -> None:
        """Check what is left to check among `items` (media, path)."""
        if project.uuid in self._stopped or not self.ready() or \
                not self.wanted():
            return
        wanted = set(self.todo(project))
        if not wanted:
            return
        if self._running:
            self._again[project.uuid] = (project, items)
            return
        files = [(media.uuid, Path(path)) for media, path in items
                 if media.uuid in wanted]
        if not files:
            return
        self._running = project.uuid
        looks = self.LOOKS and video_look.available()
        known = self.found(project)     # only their pictures are left
        stop = threading.Event()
        task = self.app.activity.add(self.title(project), stop.set)

        def work() -> None:
            found: dict[str, Video | None] = {}
            looked: list[tuple[str, Path, Video]] = []
            for done, (uuid, path) in enumerate(files, 1):
                if stop.is_set():
                    break
                # Asked here: a server that does not answer keeps only
                # this thread waiting. A file away stays to be checked.
                if not path.is_file():
                    continue
                try:
                    video = known.get(uuid) or self.look(path, stop)
                except Cancelled:
                    break
                except Exception as failure:  # noqa: BLE001 a bad file
                    if not path.is_file():
                        continue        # its disk is away: another time
                    print(f'carnet: {self.KIND} {path}: {failure}')
                    video = None
                if looks and video is not None and \
                        video.state != UNREADABLE:
                    looked.append((uuid, path, video))
                if uuid in known:
                    continue
                found[uuid] = video
                if len(found) >= self.AT_ONCE:
                    GLib.idle_add(task.update, done / len(files) /
                                  (10 if looks else 1), path.name)
                    GLib.idle_add(self._take, project, found)
                    found = {}
            if found:
                GLib.idle_add(self._take, project, found)
            # Then only, being longer: a card may be waiting to be erased.
            for done, (uuid, path, video) in enumerate(looked, 1):
                if stop.is_set():
                    break
                try:
                    video.looks = video_look.look(path, video, stop)
                except Cancelled:
                    break
                except Exception as failure:  # noqa: BLE001 a bad file
                    if not path.is_file():
                        continue
                    print(f'carnet: {self.KIND} {path}: {failure}')
                    video.looks = []    # not tried for ever
                GLib.idle_add(task.update, 0.1 + 0.9 * done / len(looked),
                              path.name)
                GLib.idle_add(self._take, project, {uuid: video})
            GLib.idle_add(finished)

        def finished() -> bool:
            task.finish()
            self._running = ''
            if stop.is_set():
                self._stopped.add(project.uuid)
                self._keep(project, {u: d for u, d in
                                     self._kept(project).items()
                                     if d is not None})
            self.emit('changed', project.uuid)
            if self._again:
                _uuid, (again, left) = self._again.popitem()
                self.scan(again, left)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=work, daemon=True).start()

    def _take(self, project, found: dict[str, Video | None]) -> bool:
        """Kept; one that could not be checked is not tried for ever."""
        known = {m.uuid for m in self.app.db.media(project.id)}
        kept = {u: d for u, d in self._kept(project).items()
                if u in known and u not in found}
        for uuid, video in found.items():
            if video is None:
                self.failed.add(uuid)
            elif uuid in known:
                kept[uuid] = self.dump(video)
        self._keep(project, kept)
        self.emit('changed', project.uuid)
        return GLib.SOURCE_REMOVE
