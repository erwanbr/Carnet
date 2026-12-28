# checks.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What is to check among the videos and sounds of a reportage: the
videos that cannot be read to their end, and the sounds with a problem
(see `video_check` and `sound_check`). A media with both is one thing to
check. This module does not import GTK."""

from __future__ import annotations

from collections.abc import Iterable
from gettext import gettext as _
from gettext import ngettext

from . import video_check
from .db import VIDEO, Media
from .sound_check import Problem
from .sound_service import Overview
from .video_check import UNREADABLE, Video, rate_text
from .video_service import edit_rate


class Checks:
    """The videos and sounds of a project, as known now."""

    def __init__(self, page, view: Overview | None = None):
        db, project = page.db, page.project
        self.sounds = view if view is not None else Overview(db, project.id)
        self.media: dict[str, Media] = self.sounds.media
        service = page.videos
        self.videos: dict[str, Video] = {} if service is None else {
            u: v for u, v in service.found(project).items()
            if u in self.media}
        self._fine = set() if service is None else service.fine(project)
        self.edit = edit_rate(db)

    # -- one media --------------------------------------------------------

    def damaged(self, uuid: str) -> Video | None:
        """The video, if it cannot be read to its end."""
        video = self.videos.get(uuid)
        return video if video is not None and video.damaged else None

    def fine(self, uuid: str) -> bool:
        """The reporter said that a damaged video is fine as it is."""
        return uuid in self._fine

    def open_problems(self, uuid: str) -> list[Problem]:
        """What is wrong with its sound, not decided yet."""
        return [] if self.sounds.state(uuid) else self.sounds.problems(uuid)

    def bad_video(self, uuid: str) -> Video | None:
        """The same for its pictures."""
        return None if self.fine(uuid) else self.damaged(uuid)

    def known(self, uuid: str) -> bool:
        return uuid in self.media and (
            self.sounds.sound(uuid) is not None or uuid in self.videos)

    def decided(self, uuid: str) -> bool:
        """It had a problem, and the reporter decided."""
        return bool(self.sounds.state(uuid)) or (
            self.fine(uuid) and self.damaged(uuid) is not None)

    # -- all of them ------------------------------------------------------

    def waiting(self) -> list[str]:
        """What is to check: the damaged videos, a part of which is lost
        for good once the card is erased, then the sounds."""
        def rank(uuid: str) -> tuple:
            media = self.media[uuid]
            return (self.videos[uuid].state != UNREADABLE,
                    media.captured_at, media.rel_path)
        damaged = sorted((u for u in self.videos if self.bad_video(u)),
                         key=rank)
        return damaged + [u for u in self.sounds.waiting()
                          if u not in damaged]

    def settings(self, uuids: Iterable[str] | None = None
                 ) -> list[tuple[str, list[str], str]]:
        """The videos filmed with other settings than the rest (among
        `uuids`): (what they are, which, why it matters). Worth knowing
        before the edit, but nothing is wrong with them."""
        chosen = set(self.videos if uuids is None else uuids)
        new = {u: v for u, v in self.videos.items() if u in chosen
               and v.state != UNREADABLE}
        found = []
        usual, odd = video_check.other_rates(new, self.videos, self.edit)
        for rate, some in sorted(odd.items()):
            found.append((ngettext(
                '%(count)d video at %(rate)s fps',
                '%(count)d videos at %(rate)s fps', len(some)) % {
                    'count': len(some), 'rate': rate_text(rate)}, some,
                (_('You edit at %s fps') if self.edit
                 else _('The others are at %s fps')) % rate_text(usual)))
        variable = [u for u, v in new.items() if v.variable]
        if variable:
            found.append((ngettext(
                '%d video with a variable frame rate',
                '%d videos with a variable frame rate',
                len(variable)) % len(variable), variable,
                _('The sound may drift in the edit: give them a constant '
                  'rate first')))
        (width, height), sizes = video_check.other_sizes(new, self.videos)
        for size, some in sorted(sizes.items()):
            found.append((ngettext(
                '%(count)d video in %(size)s',
                '%(count)d videos in %(size)s', len(some)) % {
                    'count': len(some), 'size': f'{size[0]} × {size[1]}'},
                some, _('The others are in %s') % f'{width} × {height}'))
        return found

    def unchecked(self, page) -> int:
        """How many were never checked, their file being away or the
        checks turned off."""
        return sum(self.sounds.sound(u) is None or (
            m.kind == VIDEO and page.videos is not None
            and u not in self.videos) for u, m in self.media.items())

