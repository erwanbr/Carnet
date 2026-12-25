# disks.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The external disks holding media: which one is missing, and where one
mounted elsewhere went.

While a disk is mounted, Carnet notes its identifier (the UUID of its
file system), its name and where it is mounted, if a folder of the
Preferences or a media is on it: a setting of this computer. A path whose
disk is not there can then be told from a file deleted or moved.

GIO's volumes are only asked from the main thread; `offline` asks nothing
of it and can be called from any.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from gettext import gettext as _
from pathlib import Path

from gi.repository import Gio, GLib

from .media import PHOTO, VIDEO, AUDIO, default_kind_root

SETTING = 'known_disks'

HERE = 'here'                   # its disk is there (or it is the computer's)
UNPLUGGED = 'unplugged'
UNMOUNTED = 'unmounted'         # plugged in, not mounted
GONE = 'gone'                   # the disk is there, not the folder
READ_ONLY = 'read-only'


@dataclass(frozen=True)
class Disk:
    """A disk Carnet saw: `root` is where it was mounted."""

    uuid: str
    name: str
    root: str


@dataclass(frozen=True)
class Volume:
    """A disk plugged in now; `root` is '' when it is not mounted."""

    uuid: str
    name: str
    root: str
    volume: object = None           # its Gio.Volume


@dataclass(frozen=True)
class Absence:
    """Why a path cannot be reached (`HERE`: it can, or the disk is not
    the reason)."""

    state: str = HERE
    name: str = ''
    volume: object = None
    path: str = ''


def volumes() -> list[Volume]:
    """The disks plugged in, with an identifier (main thread only)."""
    found = []
    for volume in Gio.VolumeMonitor.get().get_volumes():
        uuid = volume.get_identifier(Gio.VOLUME_IDENTIFIER_KIND_UUID) \
            or volume.get_uuid()
        if not uuid:
            continue
        mount = volume.get_mount()
        root = mount.get_root().get_path() if mount is not None else ''
        found.append(Volume(uuid, volume.get_name() or '', root or '',
                            volume))
    return found


def known_disks(db) -> list[Disk]:
    try:
        stored = json.loads(db.get_setting(SETTING) or '{}')
        return [Disk(str(uuid), str(disk['name']), str(disk['root']))
                for uuid, disk in stored.items() if disk['root']]
    except (ValueError, KeyError, TypeError, AttributeError):
        return []


def _inside(path: str | Path, root: str) -> bool:
    return Path(path).is_relative_to(root)


def _keep(db, disks: Iterable[Disk]) -> None:
    db.set_setting(SETTING, json.dumps(
        {d.uuid: {'name': d.name, 'root': d.root} for d in disks},
        ensure_ascii=False, sort_keys=True))


def remember(db, paths: Iterable[str | Path],
             present: list[Volume] | None = None) -> None:
    """Note the mounted disks that hold one of `paths`."""
    known = {disk.uuid: disk for disk in known_disks(db)}
    before = dict(known)
    paths = list(paths)
    for volume in volumes() if present is None else present:
        if volume.root and volume.root != '/' and \
                any(_inside(path, volume.root) for path in paths):
            known[volume.uuid] = Disk(volume.uuid, volume.name, volume.root)
    if known != before:
        _keep(db, known.values())


def follow(db, present: list[Volume] | None = None,
           ) -> list[tuple[str, str]]:
    """A known disk mounted elsewhere than before: the folders of the
    Preferences and the media on it follow. Returns the (old, new)
    places."""
    present = volumes() if present is None else present
    disks, moves = known_disks(db), []
    for index, disk in enumerate(disks):
        roots = [v.root for v in present if v.uuid == disk.uuid and v.root]
        if not roots or disk.root in roots:
            continue
        db.moved_folder(disk.root, roots[0])
        db.moved_settings(disk.root, roots[0])
        disks[index] = Disk(disk.uuid, disk.name, roots[0])
        moves.append((disk.root, roots[0]))
    if moves:
        _keep(db, disks)
    return moves


def _by_place(path: str | Path) -> str:
    """Where the disk of `path` would be mounted, told by its path alone
    ('' if it is not where the system mounts external disks)."""
    parts = Path(path).parts
    if parts[:3] == ('/', 'run', 'media') and len(parts) > 4:
        return str(Path(*parts[:5]))
    if parts[:2] == ('/', 'media') and len(parts) > 2:
        by_user = len(parts) > 3 and parts[2] == GLib.get_user_name()
        return str(Path(*parts[:4 if by_user else 3]))
    return ''


def _disk_of(known: list[Disk], path: str | Path) -> Disk | None:
    """The disk `path` is on, if it is not mounted there now."""
    disk = max((d for d in known if _inside(path, d.root)),
               key=lambda d: len(d.root), default=None)
    if disk is not None:
        return None if os.path.ismount(disk.root) else disk
    root = _by_place(path)
    if not root or os.path.isdir(root):
        return None
    return Disk('', Path(root).name, root)


def disk_at(known: list[Disk], path: str | Path) -> Disk | None:
    """The external disk `path` is on, mounted now or not (None: the
    computer's own)."""
    disk = max((d for d in known if _inside(path, d.root)),
               key=lambda d: len(d.root), default=None)
    if disk is None and (root := _by_place(path)):
        disk = Disk('', Path(root).name, root)
    return disk


def offline(db, path: str | Path) -> bool:
    """Whether the disk of `path` is not mounted (from any thread)."""
    return _disk_of(known_disks(db), path) is not None


def away(known: list[Disk], path: str | Path) -> str:
    """The name of the disk of `path` if it is not mounted, else ''
    (from any thread); `known`: see `known_disks`."""
    disk = _disk_of(known, path)
    return disk.name if disk is not None else ''


def plug_to_send(names: Iterable[str]) -> str:
    """What to do for the media the Cloud cannot send: their disks are
    not there."""
    return _('Plug in “%s” to send its media.') % '”, “'.join(sorted(names))


class Disks:
    """The disks as they are now, to ask of many paths (main thread)."""

    def __init__(self, db, present: list[Volume] | None = None):
        self.known = known_disks(db)
        self.present = volumes() if present is None else present

    def absence(self, path: str | Path) -> Absence:
        disk = _disk_of(self.known, path)
        if disk is None:
            return Absence(path=str(path))
        for volume in self.present:
            same = volume.uuid == disk.uuid if disk.uuid \
                else volume.name == disk.name
            if same and not volume.root:
                return Absence(UNMOUNTED, disk.name, volume.volume,
                               str(path))
        return Absence(UNPLUGGED, disk.name, None, str(path))


def chosen_folders(db, kinds: Iterable[str] = (PHOTO, VIDEO, AUDIO),
                   ) -> list[str]:
    """The folders chosen in Preferences › General for these kinds: its
    own, else the Base Directory (none if it was never chosen)."""
    base = db.get_setting('default_media_base')
    found = [default_kind_root(db, kind) or base for kind in kinds]
    return list(dict.fromkeys(folder for folder in found if folder))


def storage_problem(db, kinds: Iterable[str] = (PHOTO, VIDEO, AUDIO),
                    disks: Disks | None = None) -> Absence | None:
    """Why media of these kinds cannot be stored where the Preferences
    say (None: they can). Nothing is ever stored elsewhere instead."""
    disks = disks or Disks(db)
    for folder in chosen_folders(db, kinds):
        absence = disks.absence(folder)
        if absence.state != HERE:
            return absence
        if not os.path.isdir(folder):
            return Absence(GONE, path=folder)
        if not os.access(folder, os.W_OK | os.X_OK):
            return Absence(READ_ONLY, path=folder)
    return None


def storage_text(problem: Absence) -> str:
    if problem.state == UNPLUGGED:
        return _('Plug in “%s”: the Preferences store the media there') \
            % problem.name
    if problem.state == UNMOUNTED:
        return _('“%s” is plugged in but not mounted: the Preferences '
                 'store the media there') % problem.name
    if problem.state == READ_ONLY:
        return _('Carnet cannot write in the folder of the media: %s') \
            % problem.path
    return _('The folder of the media is not there: %s') % problem.path


def mount(absence: Absence, operation: Gio.MountOperation | None,
          failed: Callable[[str], None]) -> None:
    """Mount a disk plugged in; the system tells when it is done."""
    def done(volume, result) -> None:
        try:
            volume.mount_finish(result)
        except GLib.Error as error:
            failed(error.message)
    absence.volume.mount(Gio.MountMountFlags.NONE, operation, None, done)
