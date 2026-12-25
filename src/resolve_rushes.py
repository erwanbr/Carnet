# resolve_rushes.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The rushes of a reportage sent to DaVinci Resolve, already sorted.

A bin a day (videos, sounds and, if asked, the photos kept), each clip
with what Carnet knows: its caption (Description), tags (Keywords),
people (People), place and kind of shot (Comments), stars (Rating), Good
Take when it is kept, its colour label as a flag; the transcript of an
interview as markers, one a sentence named after who speaks (Resolve's
marker index then searches what was said); the subtitles of the
interviews in a bin of their own.

Carnet writes a plan (JSON), then either drives Resolve through its
scripting API when it is running (Resolve Studio: Preferences › System ›
General › External scripting using Local), or leaves a script in
Resolve's Workspace › Scripts menu, which reads the plan (any edition).
`apply_plan` only speaks to Resolve, so that it is the same in both
ways. This module does not import GTK.

Sent again, a reportage is brought up to date: a clip is found wherever
it was moved in the Media Pool, and what was written or marked by hand in
Resolve is kept. What Carnet wrote is remembered in the clip itself
(third-party metadata, custom data of the markers).
"""

from __future__ import annotations

import inspect
import json
import os
import sys
from collections.abc import Callable
from datetime import date
from gettext import gettext as _
from pathlib import Path

RESOLVE_ROOT = Path('/opt/resolve')
SCRIPT_NAME = 'Carnet rushes.py'
# Colour labels as Resolve's flags.
FLAGS = {'red': 'Red', 'yellow': 'Yellow', 'green': 'Green',
         'blue': 'Blue', 'purple': 'Purple'}
FIELDS = ('Description', 'Keywords', 'People', 'Comments', 'Rating',
          'Good Take')
MARKER_COLOURS = ('Blue', 'Green', 'Yellow', 'Pink', 'Cyan', 'Purple')


class ResolveError(Exception):
    pass


# -- the plan -----------------------------------------------------------------

def plan(project, items: list[dict], subtitles: list[str]) -> dict:
    """What Resolve will hold: `items` are clips {path, day, kind,
    metadata, flag, markers}; the bins are the days."""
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
            'subtitles': subtitles}


def clip(media, path: Path, people: list[str], parts=(),
         speakers=lambda _index: '', kind_label: str = '',
         kept: bool = False, protected: bool = False) -> dict:
    """A clip of the plan, from a media of Carnet."""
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
    markers = []
    names: dict[str, int] = {}
    for index, (start, end, text) in enumerate(parts):
        who = speakers(index) or ''
        colour = MARKER_COLOURS[names.setdefault(who, len(names))
                                % len(MARKER_COLOURS)]
        markers.append({'seconds': start / 1000,
                        'length': max(0.04, (end - start) / 1000),
                        'colour': colour, 'name': who or text[:40],
                        'note': text})
    return {'path': str(path), 'day': media.day if len(media.day) == 10
            else '', 'kind': media.kind,
            'metadata': {k: v for k, v in metadata.items() if v},
            'flag': FLAGS.get(media.label, ''), 'markers': markers}


# -- speaking to Resolve ------------------------------------------------------

def apply_plan(resolve, data: dict, log: Callable[[str], None] = print,
               ) -> dict:
    """Make the bins and clips of a plan in Resolve's current project, or
    bring them up to date. Returns {'count': clips, 'refused': fields
    Resolve did not take, 'missing': files it did not import}. Uses
    nothing but Resolve (it is copied into the script of Workspace ›
    Scripts)."""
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
            try:
                rate = float(item.GetClipProperty('FPS') or 0) or 25.0
            except (TypeError, ValueError):
                rate = 25.0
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
    if data.get('subtitles') and any(p not in there
                                     for p in data['subtitles']):
        add(data['subtitles'], folder_in(top, 'Subtitles'))
    pool.SetCurrentFolder(top)
    log(f'{count} clips in {data["project"]}')
    if refused:
        log(f'not taken by Resolve: {", ".join(sorted(refused))}')
    return {'count': count, 'refused': sorted(refused), 'missing': missing}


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


# -- the script of Workspace › Scripts --------------------------------------

def scripts_folder() -> Path:
    """Where Resolve looks for the scripts of its Workspace menu."""
    return Path.home() / '.local' / 'share' / 'DaVinciResolve' / \
        'Fusion' / 'Scripts' / 'Utility'


def write_script(data: dict, folder: Path | None = None) -> Path:
    """The plan and a script that applies it, in Resolve's menu. The
    plan says who was met and what they said: only its owner reads it,
    and it is removed once the clips are in."""
    folder = folder or scripts_folder()
    folder.mkdir(parents=True, exist_ok=True)
    plan_path = folder / 'Carnet rushes.json'
    plan_path.unlink(missing_ok=True)
    with open(plan_path, 'w', encoding='utf-8', opener=lambda name, flags:
              os.open(name, flags, 0o600)) as file:
        json.dump(data, file, ensure_ascii=False, indent=1)
    source = inspect.getsource(apply_plan)
    script = (
        '# Written by Carnet: the rushes of a reportage, sorted.\n'
        'from __future__ import annotations\n'
        'import json, os\n\n'
        + source + '\n\n'
        f'plan = {str(plan_path)!r}\n'
        'if os.path.exists(plan):\n'
        '    with open(plan, encoding="utf-8") as f:\n'
        '        apply_plan(resolve, json.load(f))\n'
        '    os.remove(plan)\n'
        'else:\n'
        '    print("Nothing new: send the rushes again from Carnet")\n')
    target = folder / SCRIPT_NAME
    target.write_text(script, encoding='utf-8')
    return target
