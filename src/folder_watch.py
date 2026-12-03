# folder_watch.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What changed in a project's media folder behind Carnet's back.

Photos, videos and sounds copied into the folder by hand (from a
recorder, a phone, a colleague) become media of the project, where they
are: nothing is copied. A file moved (or renamed) within the folder is
followed, and keeps its caption, tags and people: where it now is is
remembered for this computer only (`media_paths`), as "Link Media…"
does. A file that is nowhere is shown as missing, until it is found
again.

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
from pathlib import Path

from .db import Media
from .media import Cancelled, checksum, kind_of, source_key

SETTLE_SECONDS = 20         # a file younger than this may still be copied
DELIVERY_MARK = 'captions.csv'


@dataclass
class Changes:
    """What `look` found."""

    new: list[Path] = field(default_factory=list)     # to import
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
                ) -> list[Path]:
    """Every photo, video and sound under `root`, but what is left alone
    (hidden, `skip`, deliveries)."""
    skip = [Path(f) for f in skip]
    found = []
    for directory, folders, names in os.walk(root):
        here = Path(directory)
        if DELIVERY_MARK in names or _inside(here, skip):
            folders[:] = []
            continue
        folders[:] = sorted(f for f in folders if not f.startswith('.'))
        for name in sorted(names):
            if cancelled():
                raise Cancelled
            if not name.startswith('.') and kind_of(name) is not None:
                found.append(here / name)
    return found


def look(root: str | Path, items: Iterable[Media], paths: dict[str, str],
         skip: Iterable[Path] = (), adopt: bool = True,
         now: float | None = None,
         cancelled: Callable[[], bool] = lambda: False) -> Changes:
    """Compare the folder `root` with the project's media.

    `paths` are the media found elsewhere on this computer (uuid ->
    path). With `adopt` false (a mirror, which Carnet fills itself) new
    files are only used to find missing media, never imported.
    """
    root = Path(root)
    changes = Changes()
    items = list(items)
    if not root.is_dir():
        return changes
    now = time.time() if now is None else now
    known: set[Path] = set()
    absent: list[Media] = []
    for item in items:
        path = Path(paths[item.uuid]) if item.uuid in paths \
            else root / item.rel_path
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
    for path in media_files(root, skip, cancelled):
        if path in known:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        key = source_key(path.name, stat.st_size)
        candidates = [m for m in wanted.get(key, [])
                      if m.uuid not in changes.moved]
        if not candidates:          # renamed? same size, same content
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
        if not adopt or key in present_keys:
            continue                # a mirror, or a copy of a media
        if now - stat.st_mtime < SETTLE_SECONDS:
            changes.settling = True
            continue
        changes.new.append(path)
    changes.missing = [item.uuid for item in absent
                       if item.uuid not in changes.moved]
    return changes
