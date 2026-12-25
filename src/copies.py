# copies.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Where each media of a project exists: no photo in one place only.

The places Carnet knows: this computer (the file is here), each server
of the Cloud (the media was sent to it, see `cloud_service`), and the
backup disks the reporter declares (an external SSD, a NAS's folder):
there Carnet copies the missing media by itself (`backup_service`) —
verified as at the import, their XMP files with them — into
`<disk>/Carnet/<project>/`,
and remembers what it saw, so that a disk unplugged still counts. A
disk plugged in is looked at again (by size). Everything about the
copies belongs to this computer (settings). This module does not
import GTK.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
import uuid as uuidlib
from collections.abc import Callable
from dataclasses import dataclass, field
from gettext import gettext as _
from pathlib import Path

from . import disks as external
from .media import copy_verified, project_slug

FOLDER = 'Carnet'


@dataclass
class Disk:
    id: str
    name: str
    path: str
    away: bool = False      # known to be on a disk not mounted there

    @property
    def here(self) -> bool:
        """Plugged in (its folder can be read). The empty folder where
        a disk is mounted is not the disk."""
        return not self.away and Path(self.path).is_dir()

    def folder(self, project) -> Path:
        return Path(self.path) / FOLDER / disk_name(project.title)


def disk_name(title: str) -> str:
    """A project's folder name fit for any disk: exFAT and NTFS (most
    external disks) refuse < > : " | ? * and a final dot or space."""
    name = re.sub(r'[<>:"|?*\\\x00-\x1f]', ' ', project_slug(title))
    return re.sub(r'\s{2,}', ' ', name).strip(' .') or 'Project'


def load_disks(db) -> list[Disk]:
    try:
        data = json.loads(db.get_setting('backup_disks') or '[]')
    except ValueError:
        return []
    known = external.known_disks(db)
    return [Disk(str(d.get('id', '')), str(d.get('name', '')),
                 str(d.get('path', '')),
                 bool(external.away(known, str(d.get('path', '')))))
            for d in data if isinstance(d, dict) and d.get('path')]


def save_disks(db, disks: list[Disk]) -> None:
    db.set_setting('backup_disks', json.dumps(
        [{'id': d.id, 'name': d.name, 'path': d.path} for d in disks]))


def new_disk(path: str) -> Disk:
    return Disk(uuidlib.uuid4().hex[:12], Path(path).name or path, path)


def _key(disk: Disk, project) -> str:
    return f'backup_seen:{disk.id}:{project.uuid}'


def seen(db, disk: Disk, project) -> dict[str, int]:
    """What a disk was seen to hold of a project: media uuid -> size."""
    try:
        data = json.loads(db.get_setting(_key(disk, project)) or '{}')
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def set_seen(db, disk: Disk, project, found: dict[str, int]) -> None:
    db.set_setting(_key(disk, project), json.dumps(found))


@dataclass
class Media:
    """A media of the project, as the copies see it."""

    uuid: str
    relative: str           # rel_path
    size: int
    path: Path | None       # on this computer, if it is here
    sidecars: list[Path] = field(default_factory=list)
    disk: str = ''          # where the external disk it is on is mounted
    away: bool = False      # that disk is not there: the file still is on it


def scan(disk: Disk, project, media: list[Media]) -> dict[str, int]:
    """What a plugged-in disk holds now (same path, same size: the
    size noted, or that of the file if it changed since)."""
    folder = disk.folder(project)
    found = {}
    for item in media:
        try:
            size = (folder / item.relative).stat().st_size
            if size == item.size or (item.path is not None and
                                     size == item.path.stat().st_size):
                found[item.uuid] = item.size
        except OSError:
            continue
    return found


def missing(media: list[Media], have: dict[str, int]) -> list[Media]:
    """The media of this computer a disk does not hold."""
    return [m for m in media
            if m.path is not None and have.get(m.uuid) != m.size]


def elsewhere(media: list[Media], at) -> list[Media]:
    """The media not on the very disk `at` (a `disks.Disk`, or None):
    copied there, they would be in one place all the same."""
    return [m for m in media
            if at is None or not m.disk or m.disk != at.root]


def _device(path: str | Path) -> int | None:
    try:
        return os.stat(path).st_dev
    except OSError:
        return None


def copy_missing(disk: Disk, project, media: list[Media],
                 have: dict[str, int],
                 progress: Callable[[int, int], None] = lambda _d, _t: None,
                 cancel: threading.Event | None = None,
                 copied: Callable[[], None] = lambda: None,
                 ) -> tuple[dict[str, int], dict[str, str]]:
    """Copy onto the disk the media it does not have (verified), with
    their XMP files: (what it now has, the errors by media uuid). The
    disk unplugged meanwhile is no error: it ends there. `copied` hears
    of each media done."""
    folder = disk.folder(project)
    todo = missing(media, have)
    total = sum(m.size for m in todo) * 2 or 1
    done = 0
    have = dict(have)
    errors = {}
    device = _device(disk.path)
    for item in todo:
        if cancel is not None and cancel.is_set():
            break
        if device is None or _device(disk.path) != device:
            break

        def moved(count: int) -> None:
            nonlocal read
            read += count
            progress(min(done + read, total), total)

        read = 0
        name = Path(item.relative).name
        target = folder / item.relative
        try:
            if target.exists():
                # Never replaced: maybe the good one of the two.
                raise OSError(_('a different file of this name is already '
                                'on the disk'))
            if shutil.disk_usage(disk.path).free < item.path.stat().st_size:
                raise OSError(_('not enough space on the disk'))
            copy_verified(item.path, target, moved,
                          lambda: cancel is not None and cancel.is_set())
            have[item.uuid] = item.size
            copied()
        except Exception as error:  # noqa: BLE001 - Cancelled, VerifyError
            if cancel is not None and cancel.is_set():
                break
            if _device(disk.path) != device:
                break
            errors[item.uuid] = f'{name}: {error}'
        else:
            copy_sidecars(disk, project, [item], have, cancel)
        done += item.size * 2
        progress(min(done, total), total)
    return have, errors


def copy_sidecars(disk: Disk, project, media: list[Media],
                  have: dict[str, int],
                  cancel: threading.Event | None = None) -> None:
    """The XMP files of the media the disk holds, new or written since,
    onto the disk."""
    folder = disk.folder(project)
    for item in media:
        if item.path is None or item.uuid not in have:
            continue
        for sidecar in item.sidecars:
            if cancel is not None and cancel.is_set() or not disk.here:
                return
            target = (folder / item.relative).with_name(sidecar.name)
            try:
                if not sidecar.is_file():
                    continue
                # exFAT and FAT keep the time to two seconds.
                if target.exists() and sidecar.stat().st_mtime \
                        <= target.stat().st_mtime + 2:
                    continue
                fresh = target.with_name(f'.{target.name}.new')
                fresh.unlink(missing_ok=True)
                copy_verified(sidecar, fresh)
                os.replace(fresh, target)
            except Exception as error:  # noqa: BLE001 - tried again
                print(f'carnet: {sidecar.name} not copied onto '
                      f'{disk.name}: {error}', file=sys.stderr)


@dataclass
class Count:
    """How many places hold each media of a project."""

    places: dict[str, int] = field(default_factory=dict)   # uuid -> count
    by_place: dict[str, int] = field(default_factory=dict)  # place -> media
    by_disk: dict[str, int] = field(default_factory=dict)   # `Media.disk`

    def alone(self) -> list[str]:
        """The media in one place only (or none)."""
        return [u for u, n in self.places.items() if n < 2]


def count(media: list[Media], servers: dict[str, set[str]],
          disks: dict[str, dict[str, int]], here: str,
          roots: dict[str, str] | None = None) -> Count:
    """`servers`: name -> uuids sent; `disks`: name -> what was seen;
    `roots`: name -> the external disk (as `Media.disk`) it is on. A copy
    on the very disk of the media is no other place."""
    roots = roots or {}
    found = Count()
    for item in media:
        places = 0
        original = item.path is not None or item.away
        if original:
            places += 1
            if item.disk:
                found.by_disk[item.disk] = \
                    found.by_disk.get(item.disk, 0) + 1
            else:
                found.by_place[here] = found.by_place.get(here, 0) + 1
        for name, sent in servers.items():
            if item.uuid in sent:
                places += 1
                found.by_place[name] = found.by_place.get(name, 0) + 1
        for name, have in disks.items():
            if have.get(item.uuid) == item.size:
                if not (original and item.disk
                        and roots.get(name) == item.disk):
                    places += 1
                found.by_place[name] = found.by_place.get(name, 0) + 1
        found.places[item.uuid] = places
    return found
