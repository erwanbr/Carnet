# copies.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Where each media of a project exists: no photo in one place only.

The places Carnet knows: this computer (the file is here), each server
of the Cloud (the media was sent to it, see `cloud_service`), and the
backup disks the reporter declares (an external SSD, a NAS's folder):
there Carnet copies the missing media itself — verified as at the
import, their XMP files with them — into `<disk>/Carnet/<project>/`,
and remembers what it saw, so that a disk unplugged still counts. A
disk plugged in is looked at again (by size). Everything about the
copies belongs to this computer (settings). This module does not
import GTK.
"""

from __future__ import annotations

import json
import re
import threading
import uuid as uuidlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .media import copy_verified, project_slug

FOLDER = 'Carnet'


@dataclass
class Disk:
    id: str
    name: str
    path: str

    @property
    def here(self) -> bool:
        """Plugged in (its folder can be read)."""
        return Path(self.path).is_dir()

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
    return [Disk(str(d.get('id', '')), str(d.get('name', '')),
                 str(d.get('path', '')))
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
    """What a plugged-in disk holds now (same path, same size)."""
    folder = disk.folder(project)
    found = {}
    for item in media:
        try:
            if (folder / item.relative).stat().st_size == item.size:
                found[item.uuid] = item.size
        except OSError:
            continue
    return found


def copy_missing(disk: Disk, project, media: list[Media],
                 have: dict[str, int],
                 progress: Callable[[int, int], None] = lambda _d, _t: None,
                 cancel: threading.Event | None = None,
                 ) -> tuple[dict[str, int], list[str]]:
    """Copy onto the disk the media it does not have (verified), with
    their XMP files: (what it now has, the errors)."""
    folder = disk.folder(project)
    todo = [m for m in media if m.uuid not in have and m.path is not None]
    total = sum(m.size for m in todo) * 2 or 1
    done = 0
    have = dict(have)
    errors = []
    for item in todo:
        if cancel is not None and cancel.is_set():
            break

        def moved(count: int, start=done) -> None:
            progress(start + count, total)

        try:
            copy_verified(item.path, folder / item.relative, moved,
                          lambda: cancel is not None and cancel.is_set())
            for sidecar in item.sidecars:
                if sidecar.is_file():
                    copy_verified(sidecar, folder / Path(
                        item.relative).parent / sidecar.name)
            have[item.uuid] = item.size
        except OSError as error:
            errors.append(f'{Path(item.relative).name}: {error}')
        except Exception as error:  # noqa: BLE001 - Cancelled, VerifyError
            if cancel is not None and cancel.is_set():
                break
            errors.append(f'{Path(item.relative).name}: {error}')
        done += item.size * 2
        progress(done, total)
    return have, errors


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
