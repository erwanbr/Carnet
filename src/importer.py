# importer.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Importing media from a memory card, in a worker thread.

For each file: its place is given by the project's naming templates, it
is copied and verified (see `media.copy_verified`), its metadata are read
and its thumbnail made. The interface hears about it through callbacks
run in the main thread, which is also the only one using the database.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from gettext import gettext as _
from pathlib import Path
from uuid import uuid4

from gi.repository import Gio, GLib

from . import phones, thumbnails
from .db import MEDIA_KINDS, PHOTO, Media
from .media import (Cancelled, SourceFile, VerifyError, checksum,
                    base_directory, copy_verified, default_kind_roots,
                    render, source_file, template_values, unique_path)


@dataclass
class Progress:
    """Where an import stands (passed to the interface as is)."""

    total_files: int
    total_bytes: int
    done_files: int = 0
    done_bytes: int = 0
    current: str = ''
    started: float = field(default_factory=time.monotonic)

    @property
    def fraction(self) -> float:
        return self.done_bytes / self.total_bytes if self.total_bytes \
            else 1.0

    @property
    def speed(self) -> float:
        """Bytes per second since the start."""
        elapsed = time.monotonic() - self.started
        return self.done_bytes / elapsed if elapsed > 0.5 else 0.0

    @property
    def remaining(self) -> float | None:
        """Seconds left, None while unknown."""
        speed = self.speed
        if not speed:
            return None
        return (self.total_bytes - self.done_bytes) / speed


@dataclass
class Result:
    imported: int = 0
    already_there: int = 0          # same file found at its destination
    errors: list[tuple[str, str]] = field(default_factory=list)
    cancelled: bool = False


class ImportJob:
    """Copy `files` into the project's media folder `root`.

    `templates` maps a kind to its naming template; `project` gives the
    title, start date and id. Callbacks (main thread): `on_progress`
    (Progress), `on_media` (a new Media to save), `on_done` (Result).
    Each byte is read twice: once to copy, once to verify the copy.
    """

    def __init__(self, files: list[SourceFile],
                 root: Path | dict[str, Path], templates: dict,
                 project, thumbs_dir: Path, counters: dict[str, int],
                 on_progress: Callable[[Progress], None],
                 on_media: Callable[[Media], None],
                 on_done: Callable[[Result], None],
                 known: Iterable[str] = ()):
        # The names (`rel_path`) the project's media already have, some
        # of them in other folders: never given twice.
        self.known = set(known)
        self.files = files
        # The folder of each kind (see Database.kind_roots).
        self.roots = root if isinstance(root, dict) else \
            {kind: root for kind in MEDIA_KINDS}
        self.templates = templates
        self.project = project
        self.thumbs_dir = thumbs_dir
        self.counters = dict(counters)
        self._on_progress = on_progress
        self._on_media = on_media
        self._on_done = on_done
        self._cancel = threading.Event()
        self.progress = Progress(len(files),
                                 2 * sum(f.size for f in files))
        self.result = Result()
        self._last_report = 0.0
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    # -- worker thread ----------------------------------------------------

    def _report(self, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self._last_report > 0.1:
            self._last_report = now
            snapshot = Progress(**{**self.progress.__dict__})
            GLib.idle_add(self._call, self._on_progress, snapshot)

    @staticmethod
    def _call(callback, value) -> bool:
        callback(value)
        return GLib.SOURCE_REMOVE

    def _advance(self, size: int) -> None:
        self.progress.done_bytes += size
        self._report()

    def _run(self) -> None:
        taken: dict[Path, set[str]] = {}
        try:
            for source in self.files:
                if self.cancelled:
                    raise Cancelled
                self.progress.current = source.name
                self._report(force=True)
                before = self.progress.done_bytes
                try:
                    item = self._import(source, taken.setdefault(
                        Path(self.roots[source.kind]), set(self.known)))
                except Cancelled:
                    raise
                except (OSError, ValueError) as error:
                    self.result.errors.append((source.name, str(error)))
                    self.progress.done_bytes = before + 2 * source.size
                else:
                    if item is not None:
                        GLib.idle_add(self._call, self._on_media, item)
                self.progress.done_files += 1
        except Cancelled:
            self.result.cancelled = True
        self.progress.current = ''
        self._report(force=True)
        GLib.idle_add(self._call, self._on_done, self.result)

    def _values(self, source: SourceFile) -> dict:
        counter = self.counters.get(source.kind, 0) + 1
        self.counters[source.kind] = counter
        return template_values(source, self.project.title,
                               self.project.start_date, counter)

    def _import(self, source: SourceFile, taken: set[str]) -> Media | None:
        root = Path(self.roots[source.kind])
        if not root.is_dir():       # its disk unplugged: never made anew
            raise OSError(_('The folder of the media is not there: %s')
                          % root)
        if source.unread:
            source = read_now(source)
        relative = render(self.templates[source.kind], self._values(source))
        target = root / relative
        if target.is_file() and target.stat().st_size == source.size:
            # Imported before (by another machine, or before a crash)?
            same = checksum(target, cancelled=lambda: self.cancelled)
            if checksum(source.path, cancelled=lambda: self.cancelled) \
                    == same:
                self._advance(2 * source.size)
                self.result.already_there += 1
                taken.add(relative)
                return self._record(source, relative, same)
        relative = unique_path(root, relative, taken)
        taken.add(relative)
        target = root / relative
        before = self.progress.done_bytes
        for attempt in (1, 2):
            try:
                total = copy_verified(source.path, target, self._advance,
                                      lambda: self.cancelled)
                break
            except VerifyError:
                if attempt == 2:
                    raise
                self.progress.done_bytes = before   # once more
        self.result.imported += 1
        return self._record(source, relative, total)

    def _record(self, source: SourceFile, relative: str,
                total: str) -> Media:
        return make_media(source, self.project.id,
                          Path(self.roots[source.kind]), relative, total,
                          self.thumbs_dir)


def read_now(source: SourceFile) -> SourceFile:
    """A file that was only listed, with what it says of itself. Its date
    stays the one it was listed with, if it says none."""
    found = source_file(source.path, thumbnails.media_info)
    if found is None:
        raise OSError(_('It could not be read: is the device still '
                        'plugged in and unlocked?'))
    if not found.meta.get('captured_at'):
        found.captured_at = source.captured_at
    return found


def make_media(source: SourceFile, project_id: int, root: Path,
               relative: str, total: str, thumbs_dir: Path) -> Media:
    """The Media of a file now at `root/relative` (thumbnail made)."""
    meta = source.meta
    item = Media(
        None, project_id, source.kind, relative, source.name,
        source.size, source.key, total, source.captured_at,
        camera=meta.get('camera', ''), lens=meta.get('lens', ''),
        width=meta.get('width', 0), height=meta.get('height', 0),
        latitude=meta.get('latitude'), longitude=meta.get('longitude'),
        uuid=uuid4().hex)
    target = root / relative
    if source.kind != PHOTO:
        # The date was set when the file was read (see media.scan).
        info = meta if 'duration' in meta else thumbnails.media_info(target)
        item.duration = info.get('duration', 0.0)
        item.width = info.get('width', 0)
        item.height = info.get('height', 0)
    thumbnails.make_thumbnail(target, source.kind, thumbs_dir, item.uuid)
    return item


def mount_of(path: Path) -> Gio.Mount | None:
    """The mounted volume holding `path`, if it is a removable one."""
    try:
        mount = Gio.File.new_for_path(str(path)).find_enclosing_mount(None)
    except GLib.Error:
        return None
    if mount is None or not (mount.can_eject() or mount.can_unmount()):
        return None
    return mount


def cable_of(path: Path) -> str:
    """How the device holding `path` is plugged in (see
    `phones.scheme_of`), '' if it is a card, a disk or the computer."""
    return phones.scheme_of(mount_of(path))


def library_folders(db, project) -> list[Path]:
    """Where Carnet keeps media on this computer: the Base Directory and
    the folders of Preferences › General, and those of the project."""
    folders = [base_directory(db), *default_kind_roots(db).values(),
               *db.kind_roots(project.uuid).values()]
    return [Path(folder) for folder in folders if folder]


def _holds_library(root: str, library: Iterable[Path]) -> bool:
    """Whether the volume mounted at `root` has a folder of `library`.
    It reads that volume: never asked of a server (GVfs mounts those too),
    which may have stopped answering and would keep Carnet waiting."""
    top = Path(root).resolve()
    return any(folder.resolve().is_relative_to(top) for folder in library)


def is_card(mount: Gio.Mount, library: Iterable[Path] = ()) -> bool:
    """Whether a volume is a memory card (or a camera), not an external
    disk: what is taken out of its reader, when an SSD or a hard disk is
    unplugged whole. The disk holding the media library (`library`, see
    `library_folders`) never is one."""
    if phones.scheme_of(mount):     # a camera or a phone, by its cable
        return True
    drive = mount.get_drive()
    if drive is None:
        card = mount.can_eject()
    else:
        device = drive.get_identifier(
            Gio.VOLUME_IDENTIFIER_KIND_UNIX_DEVICE)
        card = drive.is_media_removable() or (
            # The card slot of a laptop.
            drive.is_removable()
            and (device or '').startswith('/dev/mmcblk'))
    if not card:                    # a server among them: never read
        return False
    root = mount.get_root()
    path = root.get_path() if root else None
    return not (path and _holds_library(path, library))


def removable_sources(library: Iterable[Path] = (),
                      ) -> list[tuple[str, Path, bool]]:
    """Mounted memory cards, then external disks: (name, folder to import
    from, whether it is a card, see `is_card`). Not the disk of the media
    library: its files are where imports go, not where they come from."""
    library = list(library)
    found = []
    for mount in Gio.VolumeMonitor.get().get_mounts():
        root = mount.get_root()
        path = root.get_path() if root else None
        if not path or mount.is_shadowed():
            continue
        if phones.scheme_of(mount):     # said neither to be ejectable
            found.append((phones.name_of(mount), Path(path), True))
            continue
        drive = mount.get_drive()
        removable = mount.can_eject() or (
            drive is not None and (drive.is_removable()
                                   or drive.is_media_removable()))
        # In this order: a server (not removable) is never read.
        if not removable or _holds_library(path, library):
            continue
        folder = Path(path)
        found.append((mount.get_name(), folder, is_card(mount, library)))
    return sorted(found, key=lambda source: not source[2])


def eject(mount: Gio.Mount, done: Callable[[bool, str], None]) -> None:
    """Eject (or unmount) a card safely; `done(ok, error message)`."""
    operation = None

    def finished(source, result, eject_it: bool) -> None:
        try:
            if eject_it:
                source.eject_with_operation_finish(result)
            else:
                source.unmount_with_operation_finish(result)
        except GLib.Error as error:
            done(False, error.message)
            return
        done(True, '')

    if mount.can_eject():
        mount.eject_with_operation(Gio.MountUnmountFlags.NONE, operation,
                                   None, finished, True)
    else:
        mount.unmount_with_operation(Gio.MountUnmountFlags.NONE, operation,
                                     None, finished, False)
