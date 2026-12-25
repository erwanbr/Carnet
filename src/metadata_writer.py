# metadata_writer.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The one writer of the media's metadata, beside them (`app.writer`).

Every caption, rating or label changed in Media, the sheet or the light
table ends up here: the media asked for are gathered for a moment (a
rating given then changed is written once), their values read from the
database when handed to the thread (never those of a stale window), and
one thread writes them, one after another — two writers never meet on
the same file. A media changed in the database while its file was being
written (synchronisation…) is written again. `flush` writes what
waits, before quitting or putting a project away.

What was last written into each file is remembered (a digest of its
fields, in the database of this computer), and `sweep` writes every
photo whose file does not say what it should: just imported, a person
renamed, a project retitled, the author changed, written before a crash,
on a disk that was away, a writing that failed. The application sweeps
when it starts, after an import or a synchronisation, and every few
minutes: nothing is ever left to a button. A photo with no digest yet
is first read: if its sidecars already say it all, they are not
rewritten.

The photos themselves are never written into, JPEGs no more than RAW
files (see `xmp`). What a JPEG says inside is read when it was just
imported (a colleague's caption…), and noted: after that, only what
another program changes in it is taken.
This module does not import GTK.
"""

from __future__ import annotations

import hashlib
import json
import queue
import sys
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from gi.repository import GLib

from .db import Database
from .media import author_name
from .xmp import (BOTH, Fields, fields_for, gexiv2, holds, sidecar_paths,
                  without_short_name, write_sidecar, writes_inside,
                  written_for)
from .xmp_watch import SYNCED, changed_since, file_values, inside_values

DELAY_MS = 1000         # what is asked meanwhile is written at once
OTHER = 'other:'        # a digest noted for another computer's file
NEW = 'new'             # noted for a photo just imported here


def digest_of(fields: Fields, style: str, beside: bool = False) -> str:
    """What identifies the metadata written for a photo; `beside`
    another of the same name, which has x.xmp."""
    text = json.dumps([asdict(fields), beside, style], sort_keys=True,
                      ensure_ascii=False)
    return hashlib.blake2b(text.encode(), digest_size=16).hexdigest()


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
    style: str
    stamp: str = ''                 # the media's updated_at then
    digest: str = ''                # of what is written
    new: bool = False               # just imported here
    stamps: dict[str, int] = field(default_factory=dict)  # Carnet's files
    said: dict[str, object] | None = None   # its JPEG inside, before
    take: bool = True               # what the file says may be taken

    def targets(self) -> list[Path]:
        """The files written: its sidecars."""
        return sidecar_paths(self.path, self.style)


@dataclass
class _Batch:
    jobs: list[_Job]
    waiters: list[tuple[set[str], Callable[[Outcome], None]]]
    absent: set[str]                # not on this computer
    done: threading.Event = field(default_factory=threading.Event)
    failed: dict[str, str] = field(default_factory=dict)
    digests: dict[str, str] = field(default_factory=dict)  # now in files
    files: dict[str, dict[str, int]] = field(default_factory=dict)
    said: dict[str, dict[str, object]] = field(default_factory=dict)
    # What another program left in a file, to be taken first.
    found: dict[str, dict[str, object]] = field(default_factory=dict)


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
        # Photos whose file does not say yet what it should: not sent
        # to a server meanwhile (they would go twice).
        self.unwritten: set[str] = set()
        # Told when files were written (the Cloud sends them).
        self.on_written: list[Callable[[], None]] = []
        # Of a set of media uuids, those whose file is another
        # computer's (a mirror): never written here.
        self.others: Callable[[set[str]], set[str]] = lambda _u: set()
        # Told of the projects (uuids) whose media took what their files
        # said, and whether people were added: shown again.
        self.on_taken: list[Callable[[set[str], bool], None]] = []
        self._taken: dict[str, dict[str, object]] = {}   # last taken
        self._no_take: set[str] = set()     # taken, still found: written
        self._sweep_timer = 0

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

    def sweep_soon(self, seconds: int = 2) -> None:
        """Sweep in a moment (many changes at once: one sweep)."""
        if not self._sweep_timer:
            self._sweep_timer = GLib.timeout_add_seconds(
                seconds, self._on_sweep_timer)

    def _on_sweep_timer(self) -> bool:
        self._sweep_timer = 0
        self.sweep()
        return GLib.SOURCE_REMOVE

    def sweep(self) -> set[str]:
        """Write every photo whose file does not say what it should
        (when written automatically); returns their uuids."""
        db = self.db
        if db.get_setting('write_metadata_auto', '1') != '1':
            return set()
        written = db.written_digests()
        context = self._context()
        wanted: dict[str, str] = {}
        theirs: dict[str, str] = {}     # left to another computer
        for project in db.list_projects():
            items = db.media(project.id)
            beside = without_short_name(m.rel_path for m in items)
            for media in items:
                if not written_for(media.kind):
                    continue
                fields = self._fields(media, context)
                if fields is None:
                    continue
                digest = digest_of(fields, context['style'],
                                   media.rel_path in beside)
                if written.get(media.uuid) == OTHER + digest:
                    theirs[media.uuid] = digest
                elif written.get(media.uuid) != digest:
                    wanted[media.uuid] = digest
        if theirs:      # still the other computer's? (it may not have it)
            mine = set(theirs) - self.others(set(theirs))
            wanted.update({uuid: theirs[uuid] for uuid in mine})
        if not wanted:
            return set()
        others = self.others(set(wanted))
        if others:      # another computer writes those, and sends them
            db.set_written({uuid: OTHER + wanted.pop(uuid)
                            for uuid in others})
        self.unwritten |= set(wanted)
        self.request(wanted)
        return set(wanted)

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

    def _context(self) -> dict:
        db = self.db
        return {'style': db.get_setting('sidecar_style', BOTH),
                'author': author_name(db),
                'rights': db.get_setting('copyright'), 'projects': {},
                'beside': {}}

    def _fields(self, media, context: dict) -> Fields | None:
        """What the file of a media should say (None: no project)."""
        projects = context['projects']
        if media.project_id not in projects:
            project = self.db.get_project(media.project_id)
            if project is None:
                return None
            people = {row['id']: row['name']
                      for row in self.db.project_people(project.id)}
            projects[media.project_id] = (
                project, people, self.db.kind_roots(project.uuid))
        project, people, _roots = projects[media.project_id]
        return fields_for(media, project.title, people, context['author'],
                          context['rights'])

    def _jobs(self, uuids: set[str]) -> list[_Job]:
        db = self.db
        context = self._context()
        written = db.written_digests()
        stamps, said = db.written_files(), db.read_inside()
        jobs = []
        for uuid in sorted(uuids):
            media = db.media_by_uuid(uuid)
            if media is None or not written_for(media.kind):
                continue            # removed meanwhile, or not a photo
            fields = self._fields(media, context)
            if fields is None:
                continue
            roots = context['projects'][media.project_id][2]
            path = db.locate(media, roots, db.media_paths([media]))
            if path is None:
                continue
            if media.project_id not in context['beside']:
                context['beside'][media.project_id] = without_short_name(
                    m.rel_path for m in db.media(media.project_id))
            jobs.append(_Job(
                uuid, path, fields, context['style'], media.updated_at,
                digest_of(fields, context['style'], media.rel_path
                          in context['beside'][media.project_id]),
                written.get(uuid) == NEW, stamps.get(uuid, {}),
                said.get(uuid), uuid not in self._no_take))
            self._no_take.discard(uuid)
        return jobs

    def _deliver(self) -> bool:
        """Note what was written, and tell who asked."""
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
            if batch.digests:
                self.db.set_written(batch.digests, batch.files,
                                    batch.said)
            if batch.found:
                self._take(batch.found)
            jobs = {job.uuid for job in batch.jobs}
            # Written, failed or away: no longer held from the servers
            # (a file that cannot be written is still sent as it is).
            held = len(self.unwritten)
            self.unwritten -= (jobs - set(batch.found)) | batch.absent
            if batch.digests or len(self.unwritten) != held:
                for told in list(self.on_written):
                    told()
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
                    found = self._outside(job)
                    if found:
                        # Taken into Carnet first, then written.
                        batch.found[job.uuid] = found
                        continue
                    # Not rewritten when they already say it all.
                    if not holds(job.path, job.fields, False, job.style):
                        write_sidecar(job.path, job.fields, job.style)
                    batch.digests[job.uuid] = job.digest
                    batch.files[job.uuid] = _stamps(job)
                    if job.said is not None:
                        batch.said[job.uuid] = job.said
                except Exception as error:  # noqa: BLE001 - go on
                    batch.failed[job.uuid] = f'{job.path.name}: {error}'
                    print(f'carnet: metadata not written: '
                          f'{batch.failed[job.uuid]}', file=sys.stderr)
            with self._lock:
                self._finished.append(batch)
            batch.done.set()
            GLib.idle_add(self._deliver)

    @staticmethod
    def _outside(job: _Job) -> dict[str, object]:
        """What a file holds that Carnet does not know yet, when it was
        not written by Carnet as it is (never written over): what
        another program changed in it (a sidecar, a JPEG) since Carnet
        wrote it wins (see `xmp_watch`); else only what Carnet lacks is
        taken."""
        inside = _look_inside(job)      # noted, even if not taken
        if not job.take:
            return {}
        changed = []
        for target in job.targets():
            try:
                mtime = target.stat().st_mtime_ns
            except OSError:
                continue
            if job.stamps.get(str(target)) != mtime:
                changed.append(target)
        if changed:
            found = file_values(job.path, job.style)
            # Written here before: another program changed it since.
            wins = any(str(target) in job.stamps for target in changed)
            taken = news(found, job.fields, wins)
            if taken:
                return taken            # then what the JPEG says
        return news(inside, job.fields, not job.new)

    def _take(self, found: dict[str, dict[str, object]]) -> None:
        """Give the media what their files said (main thread); they
        are written then."""
        db = self.db
        names = None
        projects, people_added, again = set(), False, set()
        for uuid, values in found.items():
            if self._taken.get(uuid) == values:
                # Found again as it was taken: Carnet cannot say it as
                # the file does; written as Carnet says it.
                self._no_take.add(uuid)
                again.add(uuid)
                continue
            self._taken[uuid] = values
            media = db.media_by_uuid(uuid)
            if media is None:
                continue
            project = db.get_project(media.project_id)
            if project is None:
                continue
            for key in ('caption', 'tags', 'place', 'rating', 'label',
                        'latitude', 'longitude'):
                if key in values:
                    setattr(media, key, values[key])
            for name in values.get('people', []):
                if names is None:
                    names = {row['name'].casefold(): row['id']
                             for row in db.list_people()}
                person = names.get(name.casefold())
                if person is None:
                    person = db.save_person(None, name)
                    names[name.casefold()] = person
                    people_added = True
                db.link_person(project.id, person)
                if person not in media.people:
                    media.people.append(person)
            again |= db.save_media([media])     # and its RAW or JPEG
            projects.add(project.uuid)
            again.add(uuid)
        if again:
            self.request(again)
        for told in list(self.on_taken):
            told(projects, people_added)


def _look_inside(job: _Job) -> dict[str, object]:
    """What a JPEG says inside that is to be taken: everything when it
    was just imported, else what another program changed in it since it
    was last read. What it says now is noted in the job."""
    path = job.path
    if not writes_inside(path) or gexiv2() is None:
        return {}
    before = job.stamps.get(str(path))
    try:
        mtime = path.stat().st_mtime_ns
        if before == mtime and job.said is not None:
            return {}                   # as it was
        values = inside_values(path)
    except OSError:
        return {}                       # being written, or damaged
    said = job.said
    job.stamps[str(path)] = mtime
    job.said = {key: value for key, value in values.items()
                if key in SYNCED}
    if job.new:
        return values
    if before == mtime or (before is None and said is None):
        # Carnet wrote it so in an earlier version, or the photo came
        # from another computer: Carnet knows it, maybe better since.
        return {}
    return changed_since(values, said)


def _stamps(job: _Job) -> dict[str, int]:
    """When each file of a media was written (as it is now), and its
    JPEG read."""
    found = {}
    if str(job.path) in job.stamps:
        found[str(job.path)] = job.stamps[str(job.path)]
    for target in job.targets():
        try:
            found[str(target)] = target.stat().st_mtime_ns
        except OSError:
            continue
    return found


def news(found: dict[str, object], fields: Fields, wins: bool = False
         ) -> dict[str, object]:
    """Of what a file says (`xmp_watch.file_values`), what Carnet does
    not have: what it lacks, and with `wins` (another program changed
    it since) what differs of the rating, label, keywords and caption.
    Without `wins`, nothing Carnet has is changed."""
    taken: dict[str, object] = {}
    caption = str(found.get('caption') or '')
    if caption and caption != fields.caption and \
            (wins or not fields.caption):
        taken['caption'] = caption
    if 'tags' in found:
        tags = [str(t) for t in found['tags'] if t]
        if wins:
            if sorted(set(tags)) != sorted(set(fields.tags)):
                taken['tags'] = list(dict.fromkeys(tags))
        else:
            missing = [t for t in tags if t not in fields.tags]
            if missing:
                taken['tags'] = list(dict.fromkeys(fields.tags + missing))
    if 'rating' in found and found['rating'] != fields.rating and \
            (wins or (not fields.rating and found['rating'])):
        taken['rating'] = found['rating']
    if 'label' in found and found['label'] != fields.label and \
            (wins or (not fields.label and found['label'])):
        taken['label'] = found['label']
    place = str(found.get('place') or '')
    if place and not fields.place:
        taken['place'] = place
    if fields.latitude is None and found.get('latitude') is not None \
            and found.get('longitude') is not None:
        taken['latitude'] = found['latitude']
        taken['longitude'] = found['longitude']
    known = {name.casefold() for name in fields.people}
    people = [str(n) for n in found.get('people', [])
              if str(n).strip() and str(n).casefold() not in known]
    if people:
        taken['people'] = list(dict.fromkeys(people))
    return taken
