# metadata_writer.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The one writer of the media's metadata into their files (`app.writer`).

Every caption, rating or label changed in Media, the sheet or the light
table ends up here: the media asked for are gathered for a moment (a
rating given then changed is written once), their values read from the
database when handed to the thread (never those of a stale window), and
one thread writes them, one after another — two writers never meet on
the same file. A media changed in the database while its file was being
written (synchronisation…) is written again. `flush` writes what
waits, before quitting or putting a project away. This module does not
import GTK.
"""

from __future__ import annotations

import queue
import sys
import threading
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from gi.repository import GLib

from .db import Database
from .media import author_name, checksum
from .xmp import BOTH, Fields, fields_for, write as write_xmp, written_for

DELAY_MS = 1000         # what is asked meanwhile is written at once


@dataclass
class Outcome:
    """What became of the media of one request."""

    count: int = 0                  # media written
    errors: list[str] = field(default_factory=list)
    skipped: int = 0                # not on this computer


@dataclass
class _Job:
    uuid: str
    path: Path
    fields: Fields
    inside: bool
    style: str
    stamp: str = ''                 # the media's updated_at then


@dataclass
class _Batch:
    jobs: list[_Job]
    waiters: list[tuple[set[str], Callable[[Outcome], None]]]
    absent: set[str]                # not on this computer
    done: threading.Event = field(default_factory=threading.Event)
    written: dict[str, tuple[str, int]] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)


class MetadataWriter:
    """Writes the metadata of media into their files, one at a time."""

    def __init__(self, db: Database):
        self.db = db
        self._pending: set[str] = set()
        self._waiters: list[tuple[set[str], Callable[[Outcome], None]]] = []
        self._timer = 0
        self._queue: queue.Queue[_Batch] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._finished: list[_Batch] = []
        self._lock = threading.Lock()
        self._last: _Batch | None = None
        self._listeners: list[weakref.WeakMethod] = []

    # -- asking ----------------------------------------------------------

    def request(self, uuids: Iterable[str], now: bool = False,
                done: Callable[[Outcome], None] | None = None) -> None:
        """Write the metadata of these media (photos only: see
        `xmp.written_for`), in a moment, or `now`. `done` is told what
        became of them, in the main thread."""
        uuids = set(uuids)
        if not uuids:
            return
        self._pending |= uuids
        if done is not None:
            self._waiters.append((uuids, done))
        if now:
            self._dispatch()
        elif not self._timer:
            self._timer = GLib.timeout_add(DELAY_MS, self._on_timer)

    def listen(self, method: Callable[[dict[str, tuple[str, int]]], None]
               ) -> None:
        """Tell `method` (a bound method, kept weakly) of the files
        rewritten: media uuid -> (new checksum, new size)."""
        self._listeners.append(weakref.WeakMethod(method))

    def flush(self, timeout: float = 60) -> None:
        """Write now what waits, and wait for it (main thread)."""
        for _round in range(3):         # and what changed meanwhile
            self._dispatch()
            last = self._last
            if last is not None:
                last.done.wait(timeout)
            self._deliver()
            if not self._pending:
                break
        else:
            # Changed again and again while written (a synchronisation
            # going on): its file has the values of a moment ago.
            print(f'carnet: metadata of {len(self._pending)} media still '
                  f'changing, not written', file=sys.stderr)

    # -- in the main thread ----------------------------------------------

    def _on_timer(self) -> bool:
        self._timer = 0
        self._dispatch()
        return GLib.SOURCE_REMOVE

    def _dispatch(self) -> None:
        """Read the values of what waits, and hand it to the thread."""
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        uuids, self._pending = self._pending, set()
        waiters, self._waiters = self._waiters, []
        if not uuids:
            for _uuids, done in waiters:
                done(Outcome())
            return
        batch = _Batch(self._jobs(uuids), waiters, set())
        batch.absent = uuids - {job.uuid for job in batch.jobs}
        self._last = batch
        if self._thread is None:
            self._thread = threading.Thread(target=self._work, daemon=True)
            self._thread.start()
        self._queue.put(batch)

    def _jobs(self, uuids: set[str]) -> list[_Job]:
        db = self.db
        inside = db.get_setting('write_inside', '1') == '1'
        style = db.get_setting('sidecar_style', BOTH)
        author = author_name(db)
        rights = db.get_setting('copyright')
        projects: dict[int, tuple] = {}
        jobs = []
        for uuid in sorted(uuids):
            media = db.media_by_uuid(uuid)
            if media is None or not written_for(media.kind):
                continue            # removed meanwhile, or not a photo
            if media.project_id not in projects:
                project = db.get_project(media.project_id)
                if project is None:
                    continue
                people = {row['id']: row['name']
                          for row in db.project_people(project.id)}
                projects[media.project_id] = (
                    project, people, db.kind_roots(project.uuid))
            project, people, roots = projects[media.project_id]
            path = db.locate(media, roots, db.media_paths([media]))
            if path is None:
                continue
            jobs.append(_Job(uuid, path, fields_for(
                media, project.title, people, author, rights),
                inside, style, media.updated_at))
        return jobs

    def _deliver(self) -> bool:
        """Note the new checksums, and tell who asked."""
        with self._lock:
            finished, self._finished = self._finished, []
        for batch in finished:
            # Changed while being written: the file has the older values.
            again = {job.uuid for job in batch.jobs
                     if job.uuid not in batch.absent
                     and (media := self.db.media_by_uuid(job.uuid))
                     is not None and media.updated_at != job.stamp}
            if again:
                self.request(again)
            if batch.written:
                changed = []
                for uuid, (total, size) in batch.written.items():
                    media = self.db.media_by_uuid(uuid)
                    if media is not None:
                        media.checksum, media.size = total, size
                        changed.append(media)
                if changed:
                    self.db.save_media(changed, touch=False)
                for ref in list(self._listeners):
                    method = ref()
                    if method is None:
                        self._listeners.remove(ref)
                    else:
                        method(dict(batch.written))
            jobs = {job.uuid for job in batch.jobs}
            for uuids, done in batch.waiters:
                outcome = Outcome()
                for uuid in uuids:
                    if uuid in batch.failed:
                        outcome.errors.append(batch.failed[uuid])
                    elif uuid in batch.absent:
                        outcome.skipped += 1
                    elif uuid in jobs:
                        outcome.count += 1
                done(outcome)
        return GLib.SOURCE_REMOVE

    # -- in the thread ---------------------------------------------------

    def _work(self) -> None:
        while True:
            batch = self._queue.get()
            for job in batch.jobs:
                if not job.path.is_file():
                    batch.absent.add(job.uuid)
                    continue
                try:
                    written = write_xmp(job.path, job.fields, job.inside,
                                        job.style)
                    if written == job.path:     # the photo itself
                        batch.written[job.uuid] = (
                            checksum(job.path), job.path.stat().st_size)
                except Exception as error:  # noqa: BLE001 - go on
                    batch.failed[job.uuid] = f'{job.path.name}: {error}'
                    print(f'carnet: metadata not written: '
                          f'{batch.failed[job.uuid]}', file=sys.stderr)
            with self._lock:
                self._finished.append(batch)
            batch.done.set()
            GLib.idle_add(self._deliver)
