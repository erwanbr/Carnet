# checks.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What is to check among the media of a reportage: the files damaged
since their import (`integrity`), the videos and photos that are not
whole (`video_check`, `photo_check`), the sounds with a problem
(`sound_check`), the videos filmed with other settings, and the photos
that look like notes (`photo_notes`). A media with several is one thing
to check. This module does not import GTK."""

from __future__ import annotations

from gettext import gettext as _

from . import integrity, video_check
from .dates import upper_first
from .db import FOUND, NOT_NOTE, NOTE, PHOTO, VIDEO, Media
from .photo_notes import parse
from .sound_check import Problem
from .sound_service import Overview
from .video_check import UNREADABLE, Video, rate_text
from .video_look import BROKEN
from .video_service import edit_rate, looks_wrong


class Checks:
    """The media of a project, as known now."""

    def __init__(self, page, view: Overview | None = None):
        db, project = page.db, page.project
        self.sounds = view if view is not None else Overview(db, project.id)
        shown = [i.media for i in page.items() if i.raw is None]
        self._shown = {m.uuid for m in shown}   # not the JPEG of a RAW
        self.media: dict[str, Media] = {
            **self.sounds.media, **{i.media.uuid: i.media
                                    for i in page.items()}}
        service = page.videos
        self.videos: dict[str, Video] = {} if service is None else {
            u: v for u, v in service.found(project).items()
            if u in self.media}
        self._fine = set() if service is None else service.fine(project)
        photos = page.photos
        self.photos: dict[str, Video] = {} if photos is None else {
            u: v for u, v in photos.found(project).items()
            if u in self.media}
        self._photos_fine = set() if photos is None else \
            photos.fine(project)
        # Damaged on the disk since they were imported.
        self.broken: set[str] = page.broken & self.media.keys()
        self.accepted = {
            u: before for u, before in
            integrity.accepted(db, project.uuid).items()
            if u in self.media and u not in self.broken}
        in_order = sorted((m for m in shown if m.kind == PHOTO),
                          key=lambda m: (m.captured_at, m.rel_path))
        self.notes = [m.uuid for m in in_order if m.note == FOUND]
        self.edit = edit_rate(db)
        # The usual settings, and what differs in the videos that have
        # others.
        self.usual, self.differs = self.settings()

    # -- one media --------------------------------------------------------

    def damaged(self, uuid: str) -> Video | None:
        """The video or photo, if it cannot be read to its end."""
        video = self.videos.get(uuid) or self.photos.get(uuid)
        return video if video is not None and video.damaged else None

    def fine(self, uuid: str) -> bool:
        """The reporter said that it is fine as it is."""
        return self.replaced(uuid) or uuid in (
            self._photos_fine if uuid in self.photos else self._fine)

    def replaced(self, uuid: str) -> bool:
        """The reporter put another file there, having been told: nothing
        of it is to check."""
        return uuid in self.accepted and self.accepted[uuid].replaced

    def open_problems(self, uuid: str) -> list[Problem]:
        """What is wrong with its sound, not decided yet."""
        return [] if self.sounds.state(uuid) or self.replaced(uuid) \
            else self.sounds.problems(uuid)

    def bad_video(self, uuid: str) -> Video | None:
        """The same for its pictures."""
        return None if self.fine(uuid) else self.damaged(uuid)

    def wrong_looks(self, uuid: str) -> list[str]:
        """What is wrong in the pictures of a video, decided or not."""
        return looks_wrong(self.videos[uuid]) if uuid in self.videos else []

    def looks(self, uuid: str) -> list[str]:
        """The same, not decided yet."""
        return [] if self.fine(uuid) else self.wrong_looks(uuid)

    def odd(self, uuid: str) -> str:
        """How a video differs from the others, not decided yet."""
        return '' if self.fine(uuid) else self.differs.get(uuid, '')

    def known(self, uuid: str) -> bool:
        return uuid in self.media and (
            self.sounds.sound(uuid) is not None or uuid in self.videos
            or uuid in self.photos or uuid in self.broken)

    def names(self, uuid: str) -> list[str]:
        """The names read in a photo that is, or may be, a note."""
        media = self.media[uuid]
        return [name.name for name in parse(media.note_read).names] \
            if media.note in (FOUND, NOTE) else []

    def decided(self, uuid: str) -> bool:
        """It had a problem, and the reporter decided."""
        return bool(self.sounds.state(uuid)) or uuid in self.accepted or (
            self.fine(uuid) and (self.damaged(uuid) is not None
                                 or uuid in self.differs
                                 or bool(self.wrong_looks(uuid))))

    # -- all of them ------------------------------------------------------

    def waiting(self) -> list[str]:
        """What is to check: the damaged files, a part of which is lost
        for good once the card is erased, then the sounds, the videos
        with bad pictures or filmed with other settings, and the
        notes."""
        def rank(uuid: str) -> tuple:
            media, found = self.media[uuid], self.bad_video(uuid)
            return (uuid not in self.broken,
                    found is None or found.state != UNREADABLE,
                    media.captured_at, media.rel_path)
        damaged = sorted(self.broken | {
            u for u in (*self.videos, *self.photos)
            if self.bad_video(u) or BROKEN in self.looks(u)},
            key=rank)
        return list(dict.fromkeys(
            [*damaged, *(u for u in self.sounds.waiting()
                         if not self.replaced(u)),
             *sorted((u for u in self.videos if self.looks(u)), key=rank),
             *(u for u in self.differs if self.odd(u)), *self.notes]))

    def settled(self) -> list[str]:
        """What was to check and is decided, in the order they were
        taken; the notes read, and the photos that are not notes, too."""
        waiting = set(self.waiting())
        return sorted(
            (u for u, m in self.media.items() if u not in waiting and (
                u in self.accepted
                or (m.note in (NOTE, NOT_NOTE) and u in self._shown)
                or (self.sounds.state(u) and self.sounds.problems(u))
                or (self.fine(u) and (self.damaged(u) is not None
                                      or u in self.differs
                                      or self.wrong_looks(u))))),
            key=lambda u: (self.media[u].captured_at,
                           self.media[u].rel_path))

    def settings(self) -> tuple[str, dict[str, str]]:
        """The videos filmed with other settings than the rest: (the usual
        ones, what differs in each, the first taken first)."""
        new = {u: v for u, v in self.videos.items()
               if v.state != UNREADABLE}
        found: dict[str, list[str]] = {}
        usual = []
        rate, odd = video_check.other_rates(new, self.videos, self.edit)
        if odd:
            usual.append(_('%s fps') % rate_text(rate))
        for other, uuids in odd.items():
            for uuid in uuids:
                found.setdefault(uuid, []).append(
                    _('%s fps') % rate_text(other))
        for uuid, video in new.items():
            if video.variable:
                found.setdefault(uuid, []).append(_('variable frame rate'))
        size, others = video_check.other_sizes(new, self.videos)
        if others:
            usual.append(f'{size[0]} × {size[1]}')
        for other, uuids in others.items():
            for uuid in uuids:
                found.setdefault(uuid, []).append(f'{other[0]} × {other[1]}')
        return ' · '.join(usual), {
            u: upper_first(' · '.join(found[u])) for u in sorted(
                found, key=lambda u: (not self.media[u].captured_at,
                                      self.media[u].captured_at,
                                      self.media[u].rel_path))}

    def unchecked(self, page) -> int:
        """How many videos and sounds were never checked, their file
        being away or the checks turned off."""
        return sum(self.sounds.sound(u) is None or (
            m.kind == VIDEO and page.videos is not None
            and u not in self.videos) for u, m in self.sounds.media.items())

