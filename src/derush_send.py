# derush_send.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What was kept in Derush sent to DaVinci Resolve Studio: the clips of
each day, with their tags and their markers. The files stay where they
are and as they are; nothing is made for Resolve, and nothing is
edited."""

from __future__ import annotations

from dataclasses import dataclass, field
from gettext import gettext as _
from gettext import ngettext

from . import resolve_rushes, rushes
from .media import category_label
from .rushes import KEPT, colour_of


@dataclass
class Told:
    text: str = ''
    explain: str = ''       # Resolve was not reached: what to do


@dataclass
class Gathered:
    """All that is sent, read in the window."""

    project: object
    clips: list[dict] = field(default_factory=list)
    away: int = 0               # wanted, and not on this computer


class _Gatherer:
    def __init__(self, window):
        self.window, db = window, window.db
        self.hidden = db.anonymous_people()
        self.names = {k: v for k, v in window.page.people_names().items()
                      if k not in self.hidden}
        self.markers_known = window.marker_names()
        self.found = Gathered(window.page.project)
        self._sent: dict[str, bool] = {}    # uuid → it is on this computer

    def _people(self, media) -> list[str]:
        return [self.names[p] for p in media.people if p in self.names]

    def clip(self, uuid: str) -> bool:
        """A media with its markers, once; False when it is not here."""
        if uuid in self._sent:
            return self._sent[uuid]
        window = self.window
        path = window.path_of(uuid)
        self._sent[uuid] = path is not None
        if path is None:
            self.found.away += 1
            return False
        media, rush = window.items[uuid].media, window.rush(uuid)
        said = window.said(uuid)
        markers = [(m.at, 0.0, resolve_rushes.MARKER_COLOURS[
            colour_of(m.name, self.markers_known)], m.name or _('Marker'),
            '') for m in rush.markers]
        for start, end in rush.passages:
            words = rushes.text_of(said, start, end)
            who = next((one.who for one in words if one.who), '')
            markers.append((
                start, end - start, resolve_rushes.KEPT_COLOUR,
                who or _('Kept'), '\n'.join(filter(None, (
                    ' '.join(one.text for one in words),
                    ' '.join(one.other for one in words if one.other))))))
        self.found.clips.append(resolve_rushes.clip(
            media, path, self._people(media), markers,
            category_label(media.category) if media.category else '',
            window.state(uuid) == KEPT,
            any(p in self.hidden for p in media.people)))
        return True


def gather(window) -> Gathered:
    """All that was kept, in the order it was filmed, each with the sound
    of its recorder; what was rejected is not sent."""
    made = _Gatherer(window)
    for item in sorted((item for uuid, item in window.items.items()
                        if window.state(uuid) == KEPT),
                       key=lambda i: (not i.media.day, i.media.captured_at,
                                      i.media.rel_path)):
        mate = window.mate_of(item.media.uuid)
        if made.clip(item.media.uuid) and mate is not None:
            made.clip(mate[0].uuid)
    return made.found


def send(found: Gathered) -> Told:
    """In a thread: Resolve is driven."""
    if not found.clips:
        return Told(_('None of them is on this computer'))
    try:
        data = resolve_rushes.plan(found.project, found.clips)
        try:
            resolve = resolve_rushes.connect()
        except resolve_rushes.ResolveError as failure:
            return Told(explain=_(
                '%s.\n\nOpen your project in DaVinci Resolve Studio, set '
                'Preferences › System › General › External scripting using '
                'to Local, then try again.') % failure)
        done = resolve_rushes.apply_plan(resolve, data, lambda _line: None)
    except Exception as failure:  # noqa: BLE001 - Resolve's own
        return Told(_('DaVinci Resolve said: %s') % failure)
    said = [ngettext('%d clip in DaVinci Resolve',
                     '%d clips in DaVinci Resolve',
                     done['count']) % done['count']]
    if found.away + done['missing']:
        said.append(_('%d missing') % (found.away + done['missing']))
    return Told(' · '.join(said))
