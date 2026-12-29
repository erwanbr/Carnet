# derush_send.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What was kept in Derush, sent to DaVinci Resolve Studio: the clips of
each day, their markers, and a timeline of the passages. The files stay
where they are and as they are; nothing is made for Resolve."""

from __future__ import annotations

from dataclasses import dataclass, field
from gettext import gettext as _
from gettext import ngettext

from . import resolve_rushes, rushes
from .db import VIDEO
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
    timeline: list[dict] = field(default_factory=list)
    away: int = 0               # kept, and not on this computer


def gather(window) -> Gathered:
    """What was kept, in the order it was filmed."""
    db, project = window.db, window.page.project
    hidden = db.anonymous_people()
    names = {k: v for k, v in window.page.people_names().items()
             if k not in hidden}
    found = Gathered(project)
    markers_known = window.marker_names()
    kept = sorted((item for uuid, item in window.items.items()
                   if window.state(uuid) == KEPT),
                  key=lambda i: (not i.media.day, i.media.captured_at,
                                 i.media.rel_path))
    sent = set()
    for item in kept:
        media = item.media
        path = window.path_of(media.uuid)
        if path is None:
            found.away += 1
            continue
        rush = window.rush(media.uuid)
        said = db.transcript(media.uuid)
        speakers = window.speaker_names(said) if said is not None else []
        parts = list(zip(said.parts(), speakers)) if said is not None else []
        passages = rush.passages or [(0.0, media.duration or 0.0)]
        markers = [(m.at, 0.0, resolve_rushes.MARKER_COLOURS[
            colour_of(m.name, markers_known)], m.name or _('Marker'), '')
            for m in rush.markers]
        for start, end in rush.passages:
            words = [(text.strip(), who) for (a, b, text), who in parts
                     if rushes.holds([(start, end)], a / 1000, b / 1000)]
            who = next((w for _t, w in words if w), '')
            markers.append((start, end - start, resolve_rushes.KEPT_COLOUR,
                            who or _('Kept'), ' '.join(t for t, _w in words)))
        found.clips.append(resolve_rushes.clip(
            media, path, [names[p] for p in media.people if p in names],
            markers, category_label(media.category) if media.category
            else '', True, any(p in hidden for p in media.people)))
        sent.add(media.uuid)
        mate = window.mate_of(media.uuid)
        shift, recorder = None, None
        if mate is not None:
            recorder = window.path_of(mate[0].uuid)
            shift = rush.shifts.get(mate[0].uuid)
            if recorder is not None and mate[0].uuid not in sent:
                sent.add(mate[0].uuid)
                found.clips.append(resolve_rushes.clip(
                    mate[0], recorder,
                    [names[p] for p in mate[0].people if p in names]))
        for start, end in passages:
            if end - start < rushes.SHORTEST:
                continue
            there = start - shift.at(start) if shift is not None else -1.0
            heard = recorder is not None and shift is not None and \
                shift.sure and there >= 0 and \
                there + end - start <= (mate[0].duration or 0) + 0.1
            found.timeline.append({
                'path': str(path), 'start': start, 'end': end,
                'video': media.kind == VIDEO,
                'sound': str(recorder) if heard else '',
                'sound_start': there if heard else 0.0})
    # A recorder kept for itself comes once.
    once = {}
    for clip in found.clips:
        if clip['path'] not in once or clip['metadata'].get('Good Take'):
            once[clip['path']] = clip
    found.clips = list(once.values())
    return found


def send(found: Gathered) -> Told:
    """In a thread: Resolve is driven."""
    if not found.clips:
        return Told(_('None of them is on this computer'))
    try:
        data = resolve_rushes.plan(found.project, found.clips,
                                   found.timeline)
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
    if done['unplaced']:
        said.append(_('%d not on the timeline') % done['unplaced'])
    if found.away + done['missing']:
        said.append(_('%d missing') % (found.away + done['missing']))
    return Told(' · '.join(said))
