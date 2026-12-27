# phones.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Phones and cameras plugged in with a USB cable.

They are no disks: GVfs speaks to them (MTP for a phone or a GoPro, PTP for
a camera) and shows their files in a folder of its own. It never says that
they can be ejected, which is how a memory card is told from the rest.
Two things set them apart when importing:

- a phone holds much more than its photos: only its camera folder and its
  sound recordings are looked at;
- opening a file is slow: they are listed by their name and date, and only
  those imported are read (`SourceFile.unread`).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from gi.repository import Gio, GLib

from .media import Cancelled, SourceFile, is_plain_file, kind_of

PHONE_SCHEMES = frozenset({'mtp', 'afc'})
SCHEMES = PHONE_SCHEMES | {'gphoto2'}

# Where phones and cameras keep what was taken with them, in lower case.
MEDIA_FOLDERS = frozenset({'dcim', 'recordings', 'voice recorder'})
# Among them, what was not: pictures of the screen, phone calls.
LEFT_OUT = frozenset({'screenshots', 'screen recordings', 'call'})

# 20261227_143210.jpg (Samsung), IMG_20261227_143210.jpg…: the time of the
# phone. Not PXL_… (Google), whose names are in UTC.
_NAMED = re.compile(r'(?:(?:IMG|VID|MVIMG|PANO)_)?(\d{8})_(\d{6})(?!\d)')


class Locked(OSError):
    """The phone shows nothing: locked, or access was not allowed."""


def scheme_of(source: Gio.Mount | Gio.Volume | None) -> str:
    """'mtp', 'gphoto2' or 'afc' for a mount or a volume that is a device
    plugged in by its cable, else ''."""
    if source is None:
        return ''
    root = source.get_root() if isinstance(source, Gio.Mount) or \
        hasattr(source, 'get_root') else source.get_activation_root()
    scheme = root.get_uri_scheme() if root is not None else ''
    return scheme if scheme in SCHEMES else ''


def name_of(source: Gio.Mount | Gio.Volume) -> str:
    """The name of a device, as it gives it, but for the capital some
    makers leave out: “samsung SM-S911B”. “iPhone” stays."""
    name = source.get_name()
    first = name.split(' ', 1)[0]
    if first == first.lower():
        name = name[:1].upper() + name[1:]
    return name


def unopened() -> list[Gio.Volume]:
    """The devices plugged in that the system has not opened, most often
    phones that were locked (main thread only)."""
    return [volume for volume in Gio.VolumeMonitor.get().get_volumes()
            if scheme_of(volume) and volume.get_mount() is None]


def open_device(volume: Gio.Volume, operation: Gio.MountOperation | None,
                failed: Callable[[str], None]) -> None:
    """Ask the system to open a device; it tells when it is mounted."""
    def done(source, result) -> None:
        try:
            source.mount_finish(result)
        except GLib.Error as error:
            if not error.matches(Gio.io_error_quark(),
                                 Gio.IOErrorEnum.ALREADY_MOUNTED):
                failed(error.message)
    volume.mount(Gio.MountMountFlags.NONE, operation, None, done)


def _folders(folder: Path) -> list[Path]:
    return sorted(Path(entry.path) for entry in os.scandir(folder)
                  if entry.is_dir(follow_symlinks=False)
                  and not entry.name.startswith('.'))


def media_folders(root: Path) -> list[Path]:
    """The folders of photos, videos and sounds of a device, at its top or
    in each of its storages (its own memory, its card). Raises `Locked`
    if it shows nothing at all."""
    storages = _folders(root)
    if not storages:
        raise Locked(str(root))
    found = []
    for storage in storages:
        if storage.name.lower() in MEDIA_FOLDERS:
            found.append(storage)
        else:
            found += [folder for folder in _folders(storage)
                      if folder.name.lower() in MEDIA_FOLDERS]
    return found


def named_time(name: str) -> str:
    """The time in the name of a file (ISO), '' if there is none."""
    match = _NAMED.match(name)
    if match is None:
        return ''
    try:
        return datetime.strptime(''.join(match.groups()),
                                 '%Y%m%d%H%M%S').isoformat()
    except ValueError:
        return ''


def scan(folder: Path, whole: bool,
         cancelled: Callable[[], bool] = lambda: False) -> list[SourceFile]:
    """The photos, videos and sounds of a device, oldest first, none of
    them opened. `whole`: `folder` is its root, else a folder chosen in
    it, where everything is taken."""
    found = []
    for top in media_folders(folder) if whole else [folder]:
        for directory, folders, names in os.walk(top):
            folders[:] = sorted(
                f for f in folders if not f.startswith('.')
                and not (whole and f.lower() in LEFT_OUT))
            for name in sorted(names):
                if cancelled():
                    raise Cancelled
                kind = kind_of(name)
                path = Path(directory) / name
                if kind is None or name.startswith('.') or \
                        not is_plain_file(path):
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                when = named_time(name) or datetime.fromtimestamp(
                    stat.st_mtime).isoformat(timespec='seconds')
                found.append(SourceFile(path, kind, stat.st_size, when,
                                        unread=True))
    found.sort(key=lambda f: (f.captured_at, str(f.path)))
    return found
