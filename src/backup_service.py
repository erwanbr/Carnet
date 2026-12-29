# backup_service.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Fills the backup disks by itself (`app.backup`, see `copies`).

The media of the project open are copied onto each backup disk plugged
in, without being asked: when the project opens, after an import, when
the disk is plugged in. One disk after the other, in a thread; the XMP
files changed since follow. The application's `ActivityCenter` lists the
work, `Copies of the media` and the Dashboard show it (`job`).

Stopped by hand, a disk is left alone until it is plugged in again or
asked for (`retry`); so is a media that could not be copied. Only what
happens in the thread reads the disks.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from gettext import gettext as _
from gettext import ngettext

from gi.repository import GLib, GObject

from . import copies, disks

DELAY = 2               # seconds: many changes at once, one look
TELL_EVERY = 0.2        # seconds between two signs of progress


@dataclass
class Job:
    """The media of a project, for one backup disk."""

    disk: copies.Disk
    project: object
    media: list[copies.Media]       # those it is to hold
    have: dict[str, int]            # what it was last seen to hold
    look: bool                      # look at the disk first
    skip: set[str]                  # could not be copied before
    stop: threading.Event = field(default_factory=threading.Event)
    task: object = None             # activity.Task, once it copies
    held: int = 0                   # media on the disk before copying
    total: int = 0                  # to copy
    copied: int = 0
    fraction: float = 0.0
    told: float = 0.0


class BackupService(GObject.Object):
    """Signals, with the project's uuid: `changed` (a copy began or
    ended), `progress`."""

    __gtype_name__ = 'CarnetBackupService'
    __gsignals__ = {
        'changed': (GObject.SignalFlags.RUN_LAST, None, (str,)),
        'progress': (GObject.SignalFlags.RUN_LAST, None, (str,))}

    def __init__(self, app):
        super().__init__()
        self.app = app
        self._windows: dict[str, object] = {}   # to look at, by project
        self._timer = 0
        self._jobs: list[Job] = []
        self._looked: set[tuple[str, str]] = set()  # (disk, project)
        self._stopped: set[str] = set()             # disks
        self._failed: dict[tuple[str, str], dict[str, str]] = {}
        # Copied, not said yet (disk, project): the uuids of the failures.
        self._untold: dict[tuple[str, str], set[str]] = {}
        self._closed = False

    # -- asking -----------------------------------------------------------

    def soon(self, window) -> None:
        """The media or the disks changed: copy what lacks in a moment."""
        if self._closed or window.get_application() is None:
            return              # Carnet quits, or the window was closed
        self._windows[window.project.uuid] = window
        if not self._timer and not self._jobs:
            self._timer = GLib.timeout_add_seconds(DELAY, self._start)

    def let_go(self, window) -> None:
        """A window was closed: its media are looked at again when the
        project opens. The copy under way goes on, and so does the timer:
        it is for the other windows, and sees the disks unplugged."""
        self._windows = {uuid: other for uuid, other
                         in self._windows.items() if other is not window}

    def written(self) -> None:
        """XMP files were written: those of the disks follow."""
        self._looked.clear()
        for window in self._windows_of_projects():
            self.soon(window)

    def _windows_of_projects(self) -> list:
        """The window of a transcript has a media too, and no project."""
        return [window for window in self.app.get_windows()
                if getattr(window, 'media', None) is not None
                and getattr(window, 'project', None) is not None]

    def retry(self, disk: copies.Disk, window) -> None:
        """Asked by hand: also what was stopped, or failed."""
        self._forget(disk.id)
        self.soon(window)

    def stop(self, disk_id: str) -> None:
        self._stopped.add(disk_id)
        self._quiet(disk_id)
        for job in self._jobs:
            if job.disk.id == disk_id:
                job.stop.set()

    def close(self) -> None:
        """Carnet quits: what is left is copied the next time."""
        self._closed = True
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        for job in self._jobs:
            job.stop.set()

    # -- telling ----------------------------------------------------------

    def job(self, project_uuid: str, disk_id: str = '') -> Job | None:
        """The copy under way for a project (onto this disk)."""
        return next((job for job in self._jobs if job.task is not None
                     and job.project.uuid == project_uuid
                     and disk_id in ('', job.disk.id)), None)

    def stopped(self, disk_id: str) -> bool:
        return disk_id in self._stopped

    def failed(self, disk_id: str, project_uuid: str) -> dict[str, str]:
        """The media that could not be copied, and why."""
        return self._failed.get((disk_id, project_uuid), {})

    # -- in the main thread -----------------------------------------------

    def _forget(self, disk_id: str) -> None:
        self._stopped.discard(disk_id)
        self._looked = {k for k in self._looked if k[0] != disk_id}
        for key in [k for k in self._failed if k[0] == disk_id]:
            del self._failed[key]
        self._quiet(disk_id)

    def _quiet(self, disk_id: str) -> None:
        """Nothing is left to say of this disk."""
        for key in [k for k in self._untold if k[0] == disk_id]:
            del self._untold[key]

    def _start(self) -> bool:
        from .copies_dialog import media_of
        self._timer = 0
        windows, self._windows = self._windows, {}
        db = self.app.db
        known = disks.known_disks(db)
        here = []
        for disk in copies.load_disks(db):
            if disk.here:
                here.append(disk)
            else:
                self._forget(disk.id)   # all anew when it is back
        for uuid, window in windows.items():
            media = media_of(window) if here else []
            for disk in here:
                if disk.id in self._stopped:
                    continue
                key = (disk.id, uuid)
                self._jobs.append(Job(
                    disk, window.project,
                    copies.elsewhere(media, disks.disk_at(known, disk.path)),
                    copies.seen(db, disk, window.project),
                    key not in self._looked, set(self._failed.get(key, {}))))
                self._looked.add(key)
        if self._jobs:
            threading.Thread(target=self._work, args=(list(self._jobs),),
                             daemon=True).start()
        return GLib.SOURCE_REMOVE

    def _begin(self, job: Job, held: int, total: int) -> bool:
        if self._closed or job.stop.is_set():
            return GLib.SOURCE_REMOVE
        job.held, job.total = held, total
        job.task = self.app.activity.add(
            _('Copying the media onto %s') % job.disk.name,
            lambda: self.stop(job.disk.id))
        job.task.update(0.0, self.count_text(job))
        self.emit('changed', job.project.uuid)
        return GLib.SOURCE_REMOVE

    @staticmethod
    def count_text(job: Job) -> str:
        return _('%(done)d of %(total)d') % {'done': job.copied,
                                             'total': job.total}

    def _progress(self, job: Job) -> bool:
        if job.task is not None and not self._closed:
            job.task.update(job.fraction, self.count_text(job))
            self.emit('progress', job.project.uuid)
        return GLib.SOURCE_REMOVE

    def _ended(self, job: Job, have: dict[str, int],
               errors: dict[str, str]) -> bool:
        if self._closed:
            return GLib.SOURCE_REMOVE
        db, project = self.app.db, job.project
        task, job.task = job.task, None
        self._jobs.remove(job)
        if task is not None:
            task.finish()
        if any(d.id == job.disk.id for d in copies.load_disks(db)):
            if errors:
                self._failed.setdefault((job.disk.id, project.uuid),
                                        {}).update(errors)
            if have != job.have:
                copies.set_seen(db, job.disk, project, have)
            windows = [window for window in self._windows_of_projects()
                       if window.project.uuid == project.uuid]
            text = self._news(job, task is not None, have, errors, windows)
            for window in windows:
                if have != job.have:
                    window.dashboard.show_copies()
                if text:
                    window.toast(text)
        if task is not None:
            self.emit('changed', project.uuid)
        if not self._jobs and self._windows and not self._timer:
            # Changed meanwhile.
            self._timer = GLib.timeout_add_seconds(DELAY, self._start)
        return GLib.SOURCE_REMOVE

    def _news(self, job: Job, began: bool, have: dict[str, int],
              errors: dict[str, str], windows: list) -> str:
        """What to say of a copy that ended, '' for nothing. The media
        imported are copied as they come, a few at a time: it is said
        once, when the import is over and all are copied."""
        key = (job.disk.id, job.project.uuid)
        if job.stop.is_set():
            return ''
        if began:
            if job.copied + len(errors) < job.total:
                self._untold.pop(key, None)
                return _('“%s” was unplugged: the copy goes on when it '
                         'is back') % job.disk.name
            self._untold.setdefault(key, set()).update(errors)
        if key not in self._untold or job.project.uuid in self._windows or \
                any(window.media.importing for window in windows):
            return ''
        failed = self._untold.pop(key)
        if failed:
            return ngettext('%d media could not be copied',
                            '%d media could not be copied',
                            len(failed)) % len(failed)
        if not job.disk.here or copies.missing(job.media, have):
            return ''
        return _('The media are on %s') % job.disk.name

    # -- in the thread ----------------------------------------------------

    def _work(self, jobs: list[Job]) -> None:
        for job in jobs:
            have, errors = job.have, {}
            try:
                have, errors = self._fill(job)
            except Exception as error:  # noqa: BLE001 - the next disk
                print(f'carnet: copying onto {job.disk.name}: {error}')
            GLib.idle_add(self._ended, job, have, errors)

    def _fill(self, job: Job) -> tuple[dict[str, int], dict[str, str]]:
        disk, project, media = job.disk, job.project, job.media
        have, errors = job.have, {}
        if job.stop.is_set():
            return have, errors
        if job.look:
            found = copies.scan(disk, project, media)
            if not disk.here:       # unplugged while looked at
                return have, errors
            # What is not looked at (on the disk of the media itself)
            # stays as it was seen.
            looked = {m.uuid for m in media}
            have = {**{u: s for u, s in have.items() if u not in looked},
                    **found}
        todo = [m for m in copies.missing(media, have)
                if m.uuid not in job.skip and m.path.is_file()]
        if todo:
            GLib.idle_add(self._begin, job, len(have), len(todo))

            def progress(done: int, total: int) -> None:
                job.fraction = done / total
                now = time.monotonic()
                if now - job.told >= TELL_EVERY:
                    job.told = now
                    GLib.idle_add(self._progress, job)

            def copied() -> None:
                job.copied += 1

            have, errors = copies.copy_missing(
                disk, project, todo, have, progress, job.stop, copied)
        if job.look or todo:
            copies.copy_sidecars(disk, project, media, have, job.stop)
        return have, errors
