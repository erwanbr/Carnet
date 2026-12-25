# cloud_sync.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Synchronisation between computers through a server of the Cloud.

The merging itself (see `sync`) works on a folder where each computer
writes `devices/<its id>/` and reads the others'. Here that folder is a
cache on this computer (in ~/.cache/carnet/sync/<server>), kept in step
with the server: before merging, what the other computers published is
brought down; after it, what this one publishes is sent up. One server
then does everything: the copies of the projects, the mirror of the
media and the synchronisation, without Syncthing.

On the server, under Carnet/sync/devices/<computer id>/ (or sync/ in the
folder the Carnet of the computer reached tells, beside its database):

    index           what the computer publishes (JSON, sealed if the
                    server is encrypted): path → name on the server, size
                    and a stamp of the file's version
    <path>          its files, on a server without encryption
    data/<digest>   its files, sealed, on an encrypted server (names
                    included: those of the documents could tell a lot)

Only what changed is sent or brought down. This module does not import
GTK.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from gi.repository import Gio, GLib

from . import cloud
from .cloud import CloudError, Destination, Keys
from .guards import UnsafePath, inside, valid_id
from .sync import DEVICES, TEMPORARY, SyncReport, device_id, synchronize

SYNC = 'sync'
INDEX = 'index'
LOCAL_INDEX = '.carnet-index.json'      # in the cache, never sent


def cache_dir(destination: Destination) -> Path:
    """This computer's copy of the server's synchronisation folder."""
    base = os.environ.get('XDG_CACHE_HOME') or str(Path.home() / '.cache')
    return Path(base) / 'carnet' / 'sync' / destination.id


def remote_devices(destination: Destination) -> Gio.File:
    """sync/devices on the server: under Carnet/, or where the Carnet of
    the computer reached tells (`Destination.sync`)."""
    return cloud.sync_root(destination).get_child(SYNC).get_child(DEVICES)


def _stamp(path: Path) -> str:
    stat = path.stat()
    return f'{stat.st_size}:{stat.st_mtime_ns}'


def _safe(relative: str) -> str | None:
    parts = [p for p in relative.split('/') if p]
    if not parts or any(p in ('.', '..') for p in parts):
        return None
    return '/'.join(parts)


def _read_index(folder: Gio.File, keys: Keys | None) -> dict | None:
    data = cloud._read_all(folder.get_child(INDEX))
    if data is None:
        return None
    try:
        index = json.loads(keys.open(data) if keys else data)
    except ValueError as error:
        raise CloudError('a synchronisation index is damaged') from error
    files = index.get('files') if isinstance(index, dict) else None
    return files if isinstance(files, dict) else {}


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text('utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(path: Path, files: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(files), 'utf-8')


def pull(destination: Destination, keys: Keys | None, cache: Path,
         own: str, cancel: threading.Event | None = None) -> list[str]:
    """Bring down what the other computers published. A file that
    cannot be (gone from the server, damaged) is left for next time and
    named in what is returned; the rest goes on. Three failures in a row
    stop it all (the server itself is gone): CloudError."""
    failed: list[str] = []
    in_a_row = 0
    devices = remote_devices(destination)
    try:
        children = devices.enumerate_children(
            Gio.FILE_ATTRIBUTE_STANDARD_NAME, Gio.FileQueryInfoFlags.NONE,
            None)
    except GLib.Error as error:
        if error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.NOT_FOUND):
            return failed               # nobody published yet
        raise CloudError(error.message) from error
    for info in children:
        name = info.get_name()
        # The name comes from the server: a computer's id, nothing else
        # ('a/../..' would lead out of the cache).
        if name == own or not valid_id(name):
            continue
        remote = devices.get_child(name)
        files = _read_index(remote, keys)
        if files is None:
            continue
        try:
            local = inside(cache / DEVICES, name)
        except UnsafePath:
            continue
        known = _load(local / LOCAL_INDEX)
        for relative, entry in files.items():
            if cancel is not None and cancel.is_set():
                raise cloud.Cancelled('stopped')
            path = _safe(relative)
            if path is None or not isinstance(entry, dict):
                continue
            try:
                target = inside(local, path)
            except UnsafePath:
                continue
            if known.get(relative) == entry and target.is_file():
                continue
            target.unlink(missing_ok=True)
            try:
                cloud.fetch_file(cloud.remote_file(
                    remote, str(entry.get('remote'))), target, keys, cancel)
            except cloud.Cancelled:
                raise
            except (CloudError, OSError) as error:
                # Missing here, so brought down again next time.
                in_a_row += 1
                if in_a_row >= 3:
                    raise CloudError(str(error)) from error
                failed.append(f'{path}: {error}')
                continue
            in_a_row = 0
        for relative in set(known) - set(files):     # gone over there
            path = _safe(relative)
            if path is None:
                continue
            try:
                inside(local, path).unlink(missing_ok=True)
            except UnsafePath:
                pass
        _save(local / LOCAL_INDEX, files)
    return failed


def push(destination: Destination, keys: Keys | None, cache: Path,
         own: str, cancel: threading.Event | None = None) -> int:
    """Send up what this computer publishes; returns how many files."""
    local = cache / DEVICES / own
    remote = remote_devices(destination).get_child(own)
    cloud._make_dirs(remote.get_child('data') if keys else remote, None)
    sent = _load(cache / f'.sent-{own}.json')
    files = {}
    count = 0
    for path in sorted(local.rglob('*')):
        if not path.is_file() or path.name in (LOCAL_INDEX, TEMPORARY):
            continue
        relative = path.relative_to(local).as_posix()
        stamp = _stamp(path)
        previous = sent.get(relative)
        if isinstance(previous, dict) and previous.get('stamp') == stamp:
            files[relative] = previous
            continue
        if cancel is not None and cancel.is_set():
            raise cloud.Cancelled('stopped')
        name = cloud.remote_name(relative, keys)
        target = cloud.remote_file(remote, name)
        cloud._make_dirs(target.get_parent(), None)
        cloud.send_file(path, target, keys, cancel)
        files[relative] = {'remote': name, 'size': path.stat().st_size,
                           'stamp': stamp}
        count += 1
    data = json.dumps({'format': 'carnet-sync-index', 'version': 1,
                       'files': files}, ensure_ascii=False).encode()
    cloud._write_all(remote.get_child(INDEX),
                     keys.seal(data) if keys else data)
    for relative, entry in sent.items():        # no longer published
        if relative not in files and isinstance(entry, dict):
            try:
                cloud.remote_file(remote, str(entry.get('remote'))
                                  ).delete(None)
            except GLib.Error:
                pass
    _save(cache / f'.sent-{own}.json', files)
    return count


def synchronize_via(db, destination: Destination, keys: Keys | None,
                    cancel: threading.Event | None = None,
                    progress: Callable[[str], None] = lambda _s: None,
                    ) -> SyncReport:
    """Bring down, merge, send up. Raises CloudError or SyncError."""
    cache = cache_dir(destination)
    (cache / DEVICES).mkdir(parents=True, exist_ok=True)
    own = device_id(db)
    cloud.mount(destination.root)
    cloud.require_mirror(destination, sync=True)    # never made here
    progress('pull')
    missing = pull(destination, keys, cache, own, cancel)
    progress('merge')
    report = synchronize(db, cache)
    report.errors.extend(missing)
    for line in missing:
        print(f'carnet: synchronisation: {line}', file=sys.stderr)
    progress('push')
    push(destination, keys, cache, own, cancel)
    return report
