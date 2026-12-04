# resolve_rushes.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The rushes of a reportage sent to DaVinci Resolve, already sorted.

A bin a day (videos, sounds and, if asked, the photos kept), each clip
with what Carnet knows: its caption (Description), tags (Keywords),
people (People), place and kind of shot (Comments), Good Take when it is
kept, its colour label as a flag; the transcript of an interview as
markers, one a sentence named after who speaks (Resolve's marker index
then searches what was said); the subtitles of the interviews in a bin
of their own.

Carnet writes a plan (JSON), then either drives Resolve through its
scripting API when it is running (Resolve Studio: Preferences › System ›
General › External scripting using Local), or leaves a script in
Resolve's Workspace › Scripts menu, which reads the plan (any edition).
`apply_plan` only speaks to Resolve, so that it is the same in both
ways. This module does not import GTK.
"""

from __future__ import annotations

import inspect
import json
import os
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path

RESOLVE_ROOT = Path('/opt/resolve')
SCRIPT_NAME = 'Carnet rushes.py'
# Colour labels as Resolve's flags.
FLAGS = {'red': 'Red', 'yellow': 'Yellow', 'green': 'Green',
         'blue': 'Blue', 'purple': 'Purple'}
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
            'project': project.title, 'bins': bins,
            'subtitles': subtitles}


def clip(media, path: Path, people: list[str], parts=(),
         speakers=lambda _i: '', kind_label: str = '',
         kept: bool = False) -> dict:
    """A clip of the plan, from a media of Carnet."""
    comments = ' · '.join(x for x in (media.place, kind_label) if x)
    metadata = {'Description': media.caption, 'Keywords': ', '.join(
        media.tags), 'People': ', '.join(people), 'Comments': comments}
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
               ) -> int:
    """Make the bins and clips of a plan in Resolve's current project;
    returns how many clips. Uses nothing but Resolve (it is copied into
    the script of Workspace › Scripts)."""
    project = resolve.GetProjectManager().GetCurrentProject()
    if project is None:
        raise RuntimeError('open a project in DaVinci Resolve first')
    pool = project.GetMediaPool()
    root = pool.GetRootFolder()
    existing = {f.GetName(): f for f in (root.GetSubFolderList() or [])}
    top = existing.get(data['project']) or pool.AddSubFolder(
        root, data['project'])
    count = 0
    for bin_ in data['bins']:
        inside = {f.GetName(): f for f in (top.GetSubFolderList() or [])}
        folder = inside.get(bin_['name']) or pool.AddSubFolder(
            top, bin_['name'])
        pool.SetCurrentFolder(folder)
        there = {c.GetClipProperty('File Path'): c
                 for c in (folder.GetClipList() or [])}
        paths = [c['path'] for c in bin_['clips'] if c['path'] not in there]
        for item in pool.ImportMedia(paths) or []:
            there[item.GetClipProperty('File Path')] = item
        for entry in bin_['clips']:
            item = there.get(entry['path'])
            if item is None:
                log(f'not imported: {entry["path"]}')
                continue
            count += 1
            if entry['metadata']:
                item.SetMetadata(entry['metadata'])
            if entry['flag']:
                item.ClearFlags('All')
                item.AddFlag(entry['flag'])
            if entry['markers']:
                try:
                    rate = float(item.GetClipProperty('FPS') or 0)
                except (TypeError, ValueError):
                    rate = 0.0
                rate = rate or 25.0
                taken = set((item.GetMarkers() or {}).keys())
                for marker in entry['markers']:
                    frame = int(round(marker['seconds'] * rate))
                    if frame in taken:
                        continue
                    item.AddMarker(frame, marker['colour'], marker['name'],
                                   marker['note'],
                                   max(1, int(marker['length'] * rate)))
                    taken.add(frame)
    if data.get('subtitles'):
        inside = {f.GetName(): f for f in (top.GetSubFolderList() or [])}
        folder = inside.get('Subtitles') or pool.AddSubFolder(
            top, 'Subtitles')
        pool.SetCurrentFolder(folder)
        there = {c.GetClipProperty('File Path')
                 for c in (folder.GetClipList() or [])}
        pool.ImportMedia([s for s in data['subtitles'] if s not in there])
    pool.SetCurrentFolder(top)
    log(f'{count} clips in {data["project"]}')
    return count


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
    """The plan and a script that applies it, in Resolve's menu."""
    folder = folder or scripts_folder()
    folder.mkdir(parents=True, exist_ok=True)
    plan_path = folder / 'Carnet rushes.json'
    plan_path.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                         encoding='utf-8')
    source = inspect.getsource(apply_plan)
    script = (
        '# Written by Carnet: the rushes of a reportage, sorted.\n'
        'from __future__ import annotations\n'
        'import json, os\n\n'
        + source + '\n\n'
        f'with open({str(plan_path)!r}, encoding="utf-8") as f:\n'
        '    apply_plan(resolve, json.load(f))\n')
    target = folder / SCRIPT_NAME
    target.write_text(script, encoding='utf-8')
    return target
