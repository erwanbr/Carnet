# resolve_rushes.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The rushes kept in Derush sent to DaVinci Resolve, already sorted.

A bin a day (videos and sounds), each clip with what Carnet knows: its
caption (Description), tags (Keywords), people (People), place and kind
of shot (Comments), stars (Rating), Good Take, its colour label as a
flag, and markers: those put in Derush, and one over each passage kept,
with what is said. A timeline holds the passages one after the other in
the order of the days, the sound of the recorder in its place under that
of the camera; sent again, it is a new timeline, the others stay.

Carnet drives Resolve through its scripting API while it is running
(Resolve Studio: Preferences › System › General › External scripting
using Local). No file is made. This module does not import GTK.

Sent again, a reportage is brought up to date: a clip is found wherever
it was moved in the Media Pool, and what was written or marked by hand in
Resolve is kept. What Carnet wrote is remembered in the clip itself
(third-party metadata, custom data of the markers).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from datetime import date
from gettext import gettext as _
from pathlib import Path

RESOLVE_ROOT = Path('/opt/resolve')
# Colour labels as Resolve's flags.
FLAGS = {'red': 'Red', 'yellow': 'Yellow', 'green': 'Green',
         'blue': 'Blue', 'purple': 'Purple'}
FIELDS = ('Description', 'Keywords', 'People', 'Comments', 'Rating',
          'Good Take')
# The colours of `rushes`, as those of Resolve's markers.
MARKER_COLOURS = {'orange': 'Sand', 'purple': 'Purple', 'blue': 'Blue',
                  'pink': 'Pink', 'cyan': 'Cyan', 'yellow': 'Yellow'}
KEPT_COLOUR = 'Green'


class ResolveError(Exception):
    pass


# -- the plan -----------------------------------------------------------------

def plan(project, items: list[dict], timeline: list[dict] = (),
         title: str = '') -> dict:
    """What Resolve will hold: `items` are clips {path, day, kind,
    metadata, flag, markers}; the bins are the days. `timeline`: passages
    {path, start, end, video, sound, sound_start}, in seconds; `sound`:
    the file of the recorder. Those of a story (`title`, the name of its
    timeline) also have `over`: shots {path, after, start, end} seen above
    it, `part`: the title that starts there, `alone`: a voice without a
    picture, put with the recorder."""
    from .dates import format_date
    days: dict[str, list[dict]] = {}
    for item in items:
        days.setdefault(item.get('day') or '', []).append(item)
    bins = []
    for day in sorted(days, key=lambda d: d or '~'):
        name = 'No date'
        if day:
            number = None
            if project.start_date:
                number = (date.fromisoformat(day) - date.fromisoformat(
                    project.start_date)).days + 1
            label = format_date(date.fromisoformat(day))
            name = f'Day {number:02d} · {label}' if number and \
                number > 0 else label
        bins.append({'name': name, 'clips': days[day]})
    return {'format': 'carnet-resolve', 'version': 1,
            'project': project.title, 'fields': list(FIELDS), 'bins': bins,
            'title': title or project.title, 'timeline': list(timeline)}


def clip(media, path: Path, people: list[str], markers=(),
         kind_label: str = '', kept: bool = False,
         protected: bool = False) -> dict:
    """A clip of the plan, from a media of Carnet; `markers`: (start,
    length, colour, name, note), in seconds."""
    comments = ' · '.join(x for x in (media.place, kind_label) if x)
    words = [' '.join(tag.replace(',', ' ').split()) for tag in media.tags]
    if protected:
        words.append(_('Anonymity requested'))
    if media.veiled:
        words.append(_('Hard images'))
    metadata = {'Description': media.caption, 'Keywords': ', '.join(
        words), 'People': ', '.join(people), 'Comments': comments,
        'Rating': str(media.rating) if media.rating > 0 else ''}
    if kept:
        metadata['Good Take'] = '1'
    return {'path': str(path), 'day': media.day if len(media.day) == 10
            else '', 'kind': media.kind,
            'metadata': {k: v for k, v in metadata.items() if v},
            'flag': FLAGS.get(media.label, ''), 'markers': [
                {'seconds': start, 'length': max(0.04, length),
                 'colour': colour, 'name': name, 'note': note}
                for start, length, colour, name, note in markers]}


# -- speaking to Resolve ------------------------------------------------------

def apply_plan(resolve, data: dict, log: Callable[[str], None] = print,
               ) -> dict:
    """Make the bins and clips of a plan in Resolve's current project, or
    bring them up to date. Returns {'count': clips, 'refused': fields
    Resolve did not take, 'missing': files it did not import, 'timeline':
    its name, 'unplaced': passages it did not take}. Only speaks
    to Resolve."""
    project = resolve.GetProjectManager().GetCurrentProject()
    if project is None:
        raise RuntimeError('open a project in DaVinci Resolve first')
    pool = project.GetMediaPool()
    root = pool.GetRootFolder()

    def folder_in(parent, name):
        for folder in parent.GetSubFolderList() or []:
            if folder.GetName() == name:
                return folder
        return pool.AddSubFolder(parent, name)

    def add(paths, folder):
        """Import what is nowhere in the pool yet."""
        new = [path for path in paths if path not in there]
        if new:
            pool.SetCurrentFolder(folder)
            for item in pool.ImportMedia(new) or []:
                there[item.GetClipProperty('File Path')] = item

    def words(value):
        return [w.strip() for w in str(value or '').split(',') if w.strip()]

    def number(value, default):
        try:
            return float(str(value).split()[0]) or default
        except (ValueError, IndexError):
            return default

    usual = number(project.GetSetting('timelineFrameRate'), 25.0)

    def rate_of(item):
        return number(item.GetClipProperty('FPS'), usual)

    # The clips already there, whatever bin they were moved to.
    there, folders = {}, [root]
    while folders:
        folder = folders.pop()
        for item in folder.GetClipList() or []:
            path = item.GetClipProperty('File Path')
            if path:
                there[path] = item
        folders += folder.GetSubFolderList() or []

    count, refused, missing = 0, set(), 0
    top = folder_in(root, data['project'])
    for bin_ in data['bins']:
        if any(c['path'] not in there for c in bin_['clips']):
            add([c['path'] for c in bin_['clips']],
                folder_in(top, bin_['name']))
        for entry in bin_['clips']:
            item = there.get(entry['path'])
            if item is None:
                missing += 1
                log(f'not imported: {entry["path"]}')
                continue
            count += 1
            # One field at a time: one refused does not lose the others.
            for name in data['fields']:
                value = entry['metadata'].get(name, '')
                sent = item.GetThirdPartyMetadata('carnet.' + name) or ''
                if value == sent:
                    continue
                now = words(item.GetMetadata(name))
                if now and now != words(sent):
                    continue            # written in Resolve: kept
                if item.SetMetadata(name, value):
                    item.SetThirdPartyMetadata('carnet.' + name, value)
                else:
                    refused.add(name)
            flag = entry['flag']
            sent = item.GetThirdPartyMetadata('carnet.flag') or ''
            if flag != sent:
                if sent:
                    item.ClearFlags(sent)
                if flag:
                    item.AddFlag(flag)
                item.SetThirdPartyMetadata('carnet.flag', flag)
            rate = rate_of(item)
            wanted = {}
            for marker in entry['markers']:
                key = (f'carnet:{marker["seconds"]}:{marker["name"]}:'
                       f'{marker["note"]}')
                wanted[key] = marker
            taken = set()
            for frame, marker in dict(item.GetMarkers() or {}).items():
                key = marker.get('customData') or ''
                if key.startswith('carnet:') and key not in wanted:
                    item.DeleteMarkerAtFrame(frame)     # said otherwise now
                    continue
                wanted.pop(key, None)
                taken.add(int(frame))
            for key, marker in wanted.items():
                frame = int(round(marker['seconds'] * rate))
                while frame in taken:
                    frame += 1
                item.AddMarker(frame, marker['colour'], marker['name'],
                               marker['note'],
                               max(1, int(marker['length'] * rate)), key)
                taken.add(frame)
    # The passages kept, one after the other.
    name, unplaced = '', 0
    parts = [p for p in data['timeline'] if p['path'] in there]
    extra = [p['sound'] for p in parts if p['sound']]
    if any(path not in there for path in extra):
        add(list(dict.fromkeys(extra)), folder_in(top, 'Sound'))
    pool.SetCurrentFolder(top)
    if parts:
        taken = {project.GetTimelineByIndex(i + 1).GetName()
                 for i in range(int(project.GetTimelineCount() or 0))}
        name, again = data['title'], 2
        while name in taken:
            name, again = f'{data["title"]} {again}', again + 1
        timeline = pool.CreateEmptyTimeline(name)
        if timeline is None:
            raise RuntimeError('no timeline could be made')
        project.SetCurrentTimeline(timeline)
        for kind, asked, more in (
                ('audio', any(p['sound'] or p.get('alone') for p in parts),
                 ('stereo',)),
                ('video', any(p.get('over') for p in parts), ())):
            while asked and (timeline.GetTrackCount(kind) or 0) < 2:
                if not timeline.AddTrack(kind, *more):
                    break
        first = at = int(timeline.GetStartFrame() or 0)

        def place(path, start, length, kind, track, at):
            item = there.get(path)
            if item is None:
                return False
            own = rate_of(item)
            begun = int(round(max(0.0, start) * own))
            entry = {'mediaPoolItem': item, 'startFrame': begun,
                     'endFrame': begun + max(1, int(round(length * own))) - 1,
                     'trackIndex': track, 'recordFrame': at}
            if kind:
                entry['mediaType'] = kind
            return bool(pool.AppendToTimeline([entry]))

        title = ''              # a part whose first piece was not taken
        for part in parts:
            title = part.get('part') or title
            length = part['end'] - part['start']
            if not place(part['path'], part['start'], length,
                         0 if part['video'] else 2,
                         2 if part.get('alone') else 1, at):
                unplaced += 1
                log(f'not placed: {part["path"]}')
                continue
            if part['sound']:
                place(part['sound'], part['sound_start'], length, 2, 2, at)
            for shot in part.get('over') or ():     # seen, not heard
                if not place(shot['path'], shot['start'],
                             shot['end'] - shot['start'], 1, 2,
                             at + int(round(shot['after'] * usual))):
                    unplaced += 1
            if title:
                timeline.AddMarker(at - first, 'Yellow', title, '', 1)
                title = ''
            at += max(1, int(round(length * usual)))
    log(f'{count} clips in {data["project"]}')
    if refused:
        log(f'not taken by Resolve: {", ".join(sorted(refused))}')
    return {'count': count, 'refused': sorted(refused), 'missing': missing,
            'timeline': name, 'unplaced': unplaced}


def connect():
    """Resolve, through its scripting API, if it is running and lets
    scripts in (else ResolveError, saying why)."""
    api = os.environ.get('RESOLVE_SCRIPT_API') or str(
        RESOLVE_ROOT / 'Developer' / 'Scripting')
    lib = os.environ.get('RESOLVE_SCRIPT_LIB') or str(
        RESOLVE_ROOT / 'libs' / 'Fusion' / 'fusionscript.so')
    modules = os.path.join(api, 'Modules')
    if not os.path.isdir(modules) or not os.path.isfile(lib):
        raise ResolveError('DaVinci Resolve is not installed here')
    os.environ.setdefault('RESOLVE_SCRIPT_API', api)
    os.environ.setdefault('RESOLVE_SCRIPT_LIB', lib)
    if modules not in sys.path:
        sys.path.append(modules)
    try:
        import DaVinciResolveScript as script  # noqa: N813
    except ImportError as error:
        raise ResolveError(str(error)) from error
    resolve = script.scriptapp('Resolve')
    if resolve is None:
        raise ResolveError('DaVinci Resolve is not running, or does not '
                           'let scripts in')
    return resolve
