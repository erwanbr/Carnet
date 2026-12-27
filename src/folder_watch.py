# folder_watch.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What changed in a project's media folder behind Carnet's back.

Photos, videos and sounds copied into the folder by hand (from a
recorder, a phone, a colleague) are offered (see `found_files`), to become
media of the project where they are: nothing is copied. A file moved (or renamed) within the folder is
followed, and keeps its caption, tags and people: where it now is is
remembered for this computer only (`media_paths`), as "Link Media…"
does. A file that is nowhere is shown as missing, until it is found
again.

A kind of media may have a folder of its own, shared by every project
(a photo library sorted by day, a folder of video projects…). There,
only the project's subfolders are looked at: those its naming template
gives for the days of the reportage (2026-12-03/, sahel/rush/…) and
those already holding its media; the rest of the library is not the
project's. A file of another project is never offered.

Left alone: hidden files and folders, files still being written (too
recent), the folder of the developed JPEGs, folders holding a delivery
(captions.csv), and copies of media already in the project. This module
does not import GTK.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from .db import MEDIA_KINDS, Media
from .media import (Cancelled, TemplateError, checksum, effective_template,
                    is_plain_file, kind_of, project_slug, render,
                    source_key)

SETTLE_SECONDS = 20         # a file younger than this may still be copied
DELIVERY_MARK = 'captions.csv'
MOST_DAYS = 366             # of a reportage, for its subfolders


@dataclass
class Place:
    """A folder where some kinds of the project's media are kept."""

    root: Path
    kinds: set[str]
    scopes: list[Path] | None = None    # only these subfolders (shared)
    adopt: bool = True                  # new files are offered


@dataclass
class Changes:
    """What `look` found."""

    new: list[Path] = field(default_factory=list)     # to offer
    roots: dict[Path, Path] = field(default_factory=dict)  # new -> root
    moved: dict[str, Path] = field(default_factory=dict)   # uuid -> path
    missing: list[str] = field(default_factory=list)  # uuids nowhere
    settling: bool = False          # files too recent: look again soon

    @property
    def changed(self) -> bool:
        return bool(self.new or self.moved)


def _inside(path: Path, folders: Iterable[Path]) -> bool:
    return any(path == f or f in path.parents for f in folders)


def media_files(root: Path, skip: Iterable[Path] = (),
                cancelled: Callable[[], bool] = lambda: False,
                scopes: Iterable[Path] | None = None) -> list[Path]:
    """Every photo, video and sound under `root` (or only under its
    subfolders `scopes`), but what is left alone (hidden, `skip`,
    deliveries)."""
    skip = [Path(f) for f in skip]
    starts = [root] if scopes is None else sorted(
        {Path(s) for s in scopes if Path(s).is_dir()
         and root in Path(s).parents})
    found: list[Path] = []
    for start in starts:
        if any(other in start.parents for other in starts):
            continue                    # inside another scope
        for directory, folders, names in os.walk(start):
            here = Path(directory)
            if DELIVERY_MARK in names or _inside(here, skip) or \
                    any(part.startswith('.')
                        for part in here.relative_to(root).parts):
                folders[:] = []
                continue
            folders[:] = sorted(f for f in folders
                                if not f.startswith('.'))
            for name in sorted(names):
                if cancelled():
                    raise Cancelled
                if not name.startswith('.') and \
                        kind_of(name) is not None and \
                        is_plain_file(here / name):
                    found.append(here / name)
    return found


def template_folders(template: str, title: str, first: date | None,
                     last: date | None) -> list[str] | None:
    """The subfolders (relative) a naming template gives for each day of
    a reportage; None when they depend on more than the day and the
    project (the camera, the file's name…), or without dates."""
    if first is None:
        return None
    last = last or first
    days = min((last - first).days, MOST_DAYS)
    found = []
    for offset in range(max(0, days) + 1):
        day = first + timedelta(days=offset)
        variants = set()
        for name, camera, hour, counter in (('a', '', 9, 1),
                                            ('b', 'Z', 18, 2)):
            values = {'captured': datetime(day.year, day.month, day.day,
                                           hour, 15, 30),
                      'name': name, 'ext': '.x', 'camera': camera,
                      'reportage_day': offset + 1,
                      'project': project_slug(title), 'counter': counter}
            try:
                variants.add(str(Path(render(template, values)).parent))
            except (TemplateError, KeyError, ValueError):
                return None
        if len(variants) != 1:
            return None
        folder = variants.pop()
        if folder in ('', '.'):
            return None                 # files straight into the folder
        if folder not in found:
            found.append(folder)
    return found


def places(db, project, items: Iterable[Media],
           paths: dict[str, str]) -> list[Place]:
    """Where the project's media are kept on this computer, and what of
    each folder is the project's: all of its own media folder, only the
    project's subfolders of a folder shared by every project."""
    base = db.media_root(project.uuid)
    roots: dict[str, set[str]] = {}
    for kind, root in db.kind_roots(project.uuid).items():
        if root:
            roots.setdefault(root, set()).add(kind)
    first = date.fromisoformat(project.start_date) \
        if project.start_date else None
    last = date.fromisoformat(project.end_date) \
        if project.end_date else None
    items = list(items)
    found = []
    for root, kinds in roots.items():
        if root == base:
            found.append(Place(Path(root), kinds))
            continue
        scopes: list[Path] = []
        for kind in kinds:
            folders = template_folders(
                effective_template(db, project, kind), project.title,
                first, last) or []
            scopes += [Path(root) / folder for folder in folders]
        for item in items:
            if item.kind in kinds and item.uuid not in paths:
                folder = (Path(root) / item.rel_path).parent
                if folder != Path(root):
                    scopes.append(folder)
        found.append(Place(Path(root), kinds, list(dict.fromkeys(scopes))))
    return found


def others_files(db, project) -> set[Path]:
    """Where the media of the other projects are on this computer."""
    found: set[Path] = set()
    for other in db.list_projects():
        if other.uuid == project.uuid:
            continue
        media = db.media(other.id)
        roots = db.kind_roots(other.uuid)
        paths = db.media_paths(media)
        for item in media:
            path = db.locate(item, roots, paths)
            if path is not None:
                found.add(path)
    return found


def look(where: str | Path | list[Place], items: Iterable[Media],
         paths: dict[str, str], skip: Iterable[Path] = (),
         adopt: bool = True, now: float | None = None,
         cancelled: Callable[[], bool] = lambda: False,
         foreign: set[Path] = frozenset(),
         removed: set[str] = frozenset()) -> Changes:
    """Compare the folders of the project's media with its media.

    `where` is a folder (all kinds, all of it) or `places`. `paths` are
    the media found elsewhere on this computer (uuid -> path). With
    `adopt` false (a mirror, which Carnet fills itself) new files are
    only used to find missing media, never imported; `foreign` files
    (other projects') never are, nor those of media removed from the
    project (`removed`: their `source_key`s).
    """
    if not isinstance(where, list):
        where = [Place(Path(where), set(MEDIA_KINDS))]
    changes = Changes()
    items = list(items)
    now = time.time() if now is None else now
    root_of = {kind: place.root for place in where for kind in place.kinds}
    known: set[Path] = set()
    absent: list[Media] = []
    for item in items:
        if item.uuid in paths:
            path = Path(paths[item.uuid])
        elif item.kind in root_of:
            path = root_of[item.kind] / item.rel_path
        else:
            continue                    # nowhere to look for it
        known.add(path)
        if not path.exists():
            absent.append(item)
    gone = {item.uuid for item in absent}
    present_keys = {source_key(name, item.size) for item in items
                    if item.uuid not in gone
                    for name in (Path(item.rel_path).name,
                                 item.original_name)}
    wanted: dict[str, list[Media]] = {}
    for item in absent:
        for name in (Path(item.rel_path).name, item.original_name):
            key = source_key(name, item.size)
            if item not in wanted.setdefault(key, []):
                wanted[key].append(item)
    for place in where:
        if not place.root.is_dir():
            continue
        for path in media_files(place.root, skip, cancelled, place.scopes):
            if path in known or path in foreign:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            key = source_key(path.name, stat.st_size)
            candidates = [m for m in wanted.get(key, [])
                          if m.uuid not in changes.moved]
            if not candidates:      # renamed? same size, same content
                candidates = [m for m in absent
                              if m.size == stat.st_size and m.checksum
                              and m.uuid not in changes.moved]
            match = None
            if len(candidates) == 1 and not candidates[0].checksum:
                match = candidates[0]
            elif candidates:
                total = checksum(path, cancelled=cancelled)
                match = next((m for m in candidates
                              if m.checksum == total), None) or next(
                    (m for m in candidates if not m.checksum
                     and key in wanted), None)
            if match is not None:
                changes.moved[match.uuid] = path
                continue
            if not adopt or not place.adopt or key in present_keys or \
                    key in removed or kind_of(path.name) not in place.kinds:
                continue            # a mirror, a copy, another kind's,
                #                     one removed from the project
            if now - stat.st_mtime < SETTLE_SECONDS:
                changes.settling = True
                continue
            changes.new.append(path)
            changes.roots[path] = place.root
    changes.missing = [item.uuid for item in absent
                       if item.uuid not in changes.moved]
    return changes
