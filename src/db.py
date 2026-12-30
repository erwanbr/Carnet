# db.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""SQLite storage for Carnet.

Projects, with their places, tags and people, and what is recorded inside
a project: its agenda (events and tasks), budget, notes and files.
Changing anything inside a project refreshes the project's `updated_at`,
which is what backups compare when they are merged.
"""

from __future__ import annotations

import hashlib
import contextlib
import json
import os
import re
import shutil
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from .contacts import contact_keys, split_contact, with_rest
from .guards import UnsafePath, valid_id, valid_stamp  # noqa: F401
from .textutils import fold, unique_names

DEFAULT_NAMING_TEMPLATE = (
    '{date:%Y-%m-%d}/{category}/{camera}_{counter:04d}{ext}')

PersonLinks = Iterable[tuple[int, str]]   # (person id, role)

IN_PROGRESS = 'in-progress'
UPCOMING = 'upcoming'
FINISHED = 'finished'
UNDATED = 'undated'
STATUSES = (IN_PROGRESS, UPCOMING, FINISHED, UNDATED)

EVENT = 'event'
TASK = 'task'
EXPENSE = 'expense'
INCOME = 'income'

PHOTO = 'photo'
VIDEO = 'video'
AUDIO = 'audio'
MEDIA_KINDS = (PHOTO, VIDEO, AUDIO)
# Colour labels, in Lightroom's order (keys 6 to 9, then purple).
LABELS = ('red', 'yellow', 'green', 'blue', 'purple')
REJECTED = -1                       # the rating of a rejected media

# Table -> kind of record, as remembered in `deletions`.
KINDS = {'agenda': 'agenda', 'transactions': 'transaction', 'notes': 'note',
         'folders': 'folder', 'files': 'file', 'media': 'media',
         'pins': 'pin', 'transcripts': 'transcript',
         'documents': 'document', 'sequences': 'sequence',
         'fact_checks': 'fact_check',
         'media_faces': 'faces', 'walls': 'wall',
         'media_sounds': 'sound', 'media_videos': 'video',
         'media_rushes': 'rush', 'stories': 'story'}

# One entry per schema version. Never edit an entry once released:
# append a new one instead.
MIGRATIONS = [
    """
    CREATE TABLE projects (
        id INTEGER PRIMARY KEY,
        title TEXT NOT NULL,
        start_date TEXT,
        end_date TEXT,
        summary TEXT NOT NULL DEFAULT '',
        root_dir TEXT NOT NULL DEFAULT '',
        naming_template TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE places (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE,
        kind TEXT,
        parent_id INTEGER REFERENCES places(id) ON DELETE SET NULL,
        latitude REAL,
        longitude REAL
    );
    CREATE TABLE project_places (
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        place_id INTEGER NOT NULL
            REFERENCES places(id) ON DELETE CASCADE,
        PRIMARY KEY (project_id, place_id)
    );

    CREATE TABLE tags (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE
    );
    CREATE TABLE project_tags (
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        tag_id INTEGER NOT NULL
            REFERENCES tags(id) ON DELETE CASCADE,
        PRIMARY KEY (project_id, tag_id)
    );

    CREATE TABLE people (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT '',
        contact TEXT NOT NULL DEFAULT '',
        notes TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE project_people (
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        person_id INTEGER NOT NULL
            REFERENCES people(id) ON DELETE CASCADE,
        role TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (project_id, person_id)
    );
    """,
    # Cover images, plus the stable identity and modification time that
    # backups need to be merged between machines.
    """
    ALTER TABLE projects ADD COLUMN cover_path TEXT NOT NULL DEFAULT '';
    ALTER TABLE projects ADD COLUMN uuid TEXT;
    ALTER TABLE projects ADD COLUMN updated_at TEXT NOT NULL DEFAULT '';
    UPDATE projects
        SET uuid = lower(hex(randomblob(16))),
            updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now');
    CREATE UNIQUE INDEX projects_uuid ON projects (uuid);

    ALTER TABLE people ADD COLUMN uuid TEXT;
    UPDATE people SET uuid = lower(hex(randomblob(16)));
    CREATE UNIQUE INDEX people_uuid ON people (uuid);
    """,
    # Inside a project: agenda, budget, notes and files.
    """
    CREATE TABLE agenda (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        title TEXT NOT NULL,
        day TEXT,
        start_time TEXT,
        end_time TEXT,
        location TEXT NOT NULL DEFAULT '',
        details TEXT NOT NULL DEFAULT '',
        done INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX agenda_project ON agenda (project_id, day);

    CREATE TABLE transactions (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        day TEXT,
        category TEXT NOT NULL,
        label TEXT NOT NULL DEFAULT '',
        amount INTEGER NOT NULL,
        currency TEXT NOT NULL,
        notes TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX transactions_project ON transactions (project_id, day);

    CREATE TABLE notes (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        day TEXT,
        title TEXT NOT NULL DEFAULT '',
        body TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX notes_project ON notes (project_id, day);

    CREATE TABLE folders (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        parent_id INTEGER REFERENCES folders(id) ON DELETE CASCADE,
        name TEXT NOT NULL
    );
    CREATE INDEX folders_project ON folders (project_id);

    CREATE TABLE files (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        folder_id INTEGER REFERENCES folders(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        original_name TEXT NOT NULL DEFAULT '',
        stored_name TEXT NOT NULL,
        mime TEXT NOT NULL DEFAULT '',
        size INTEGER NOT NULL DEFAULT 0,
        added_at TEXT NOT NULL
    );
    CREATE INDEX files_project ON files (project_id, folder_id);
    CREATE TABLE file_tags (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        name TEXT NOT NULL COLLATE NOCASE,
        PRIMARY KEY (file_id, name)
    );
    """,    # Rich text notes: 'markdown' bodies; older ones stay plain 'text'.
    """
    ALTER TABLE notes ADD COLUMN body_format TEXT NOT NULL DEFAULT 'text';
    """,
    # Media (photos, videos, sounds) with their tags and people. Paths are
    # relative to a media folder chosen on each machine: `media_roots`, and
    # `media_paths` for media found elsewhere when they were re-linked,
    # belong to this machine only (never exported nor synchronised).
    # `media_roots` takes over from `projects.root_dir`, left unused.
    """
    CREATE TABLE media (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        rel_path TEXT NOT NULL,
        original_name TEXT NOT NULL,
        size INTEGER NOT NULL,
        source_key TEXT NOT NULL,
        checksum TEXT NOT NULL DEFAULT '',
        captured_at TEXT NOT NULL DEFAULT '',
        imported_at TEXT NOT NULL DEFAULT '',
        camera TEXT NOT NULL DEFAULT '',
        lens TEXT NOT NULL DEFAULT '',
        width INTEGER NOT NULL DEFAULT 0,
        height INTEGER NOT NULL DEFAULT 0,
        duration REAL NOT NULL DEFAULT 0,
        latitude REAL,
        longitude REAL,
        caption TEXT NOT NULL DEFAULT '',
        place TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT '',
        rating INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX media_project ON media (project_id, captured_at);
    CREATE INDEX media_source ON media (source_key);
    CREATE TABLE media_tags (
        media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
        name TEXT NOT NULL COLLATE NOCASE,
        PRIMARY KEY (media_id, name)
    );
    CREATE TABLE media_people (
        media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
        person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
        PRIMARY KEY (media_id, person_id)
    );
    CREATE TABLE media_roots (
        project_uuid TEXT PRIMARY KEY,
        path TEXT NOT NULL
    );
    CREATE TABLE media_paths (
        media_uuid TEXT PRIMARY KEY,
        path TEXT NOT NULL
    );
    INSERT INTO media_roots (project_uuid, path)
        SELECT uuid, root_dir FROM projects
        WHERE root_dir != '' AND uuid IS NOT NULL;
    ALTER TABLE projects ADD COLUMN photo_template TEXT NOT NULL DEFAULT '';
    ALTER TABLE projects ADD COLUMN video_template TEXT NOT NULL DEFAULT '';
    ALTER TABLE projects ADD COLUMN audio_template TEXT NOT NULL DEFAULT '';
    """,
    # Synchronisation between machines: every record has its own time of
    # change, deletions are remembered, and the project's own fields have
    # theirs (`updated_at` also moves when anything inside changes).
    # `local_settings` belongs to this machine (device id, sync folder…).
    """
    ALTER TABLE projects ADD COLUMN meta_updated_at TEXT NOT NULL DEFAULT '';
    UPDATE projects SET meta_updated_at = updated_at;
    ALTER TABLE agenda ADD COLUMN updated_at TEXT NOT NULL DEFAULT '';
    ALTER TABLE transactions ADD COLUMN updated_at TEXT NOT NULL DEFAULT '';
    ALTER TABLE folders ADD COLUMN updated_at TEXT NOT NULL DEFAULT '';
    ALTER TABLE files ADD COLUMN updated_at TEXT NOT NULL DEFAULT '';
    ALTER TABLE media ADD COLUMN updated_at TEXT NOT NULL DEFAULT '';
    ALTER TABLE people ADD COLUMN updated_at TEXT NOT NULL DEFAULT '';
    UPDATE agenda SET updated_at = (SELECT p.updated_at FROM projects p
                                    WHERE p.id = agenda.project_id);
    UPDATE transactions SET updated_at = (
        SELECT p.updated_at FROM projects p
        WHERE p.id = transactions.project_id);
    UPDATE folders SET updated_at = (SELECT p.updated_at FROM projects p
                                     WHERE p.id = folders.project_id);
    UPDATE files SET updated_at = (SELECT p.updated_at FROM projects p
                                   WHERE p.id = files.project_id);
    UPDATE media SET updated_at = (SELECT p.updated_at FROM projects p
                                   WHERE p.id = media.project_id);
    UPDATE people SET updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now');
    CREATE TABLE deletions (
        uuid TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        project_uuid TEXT NOT NULL DEFAULT '',
        deleted_at TEXT NOT NULL
    );
    CREATE TABLE local_settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    # The budget's reference currency and the exchange rates used to add
    # up lines in other currencies (JSON: code -> rate, date, source).
    """
    ALTER TABLE projects ADD COLUMN currency TEXT NOT NULL DEFAULT '';
    ALTER TABLE projects ADD COLUMN exchange_rates TEXT NOT NULL
        DEFAULT '{}';
    """,
    # A receipt for a budget line: the uuid of a file of the project.
    """
    ALTER TABLE transactions ADD COLUMN receipt TEXT NOT NULL DEFAULT '';
    """,
    # Colour labels of media (red, yellow, green, blue, purple), as in
    # Lightroom and darktable; a rating of -1 means rejected.
    """
    ALTER TABLE media ADD COLUMN label TEXT NOT NULL DEFAULT '';
    """,
    # Pins put on the map of a project (meeting points, checkpoints…).
    """
    CREATE TABLE pins (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        latitude REAL NOT NULL,
        longitude REAL NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        notes TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX pins_project ON pins (project_id);
    """,
    # Transcripts of interviews (sounds and videos).
    """
    CREATE TABLE transcripts (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        media_uuid TEXT NOT NULL,
        language TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        segments TEXT NOT NULL DEFAULT '[]',
        updated_at TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX transcripts_project ON transcripts (project_id);
    """,
    # Transcripts translated into the reporter's language.
    """
    ALTER TABLE transcripts ADD COLUMN translation TEXT NOT NULL DEFAULT '';
    """,
    # The title of the PDF offered to editors (its text: the summary).
    """
    ALTER TABLE projects ADD COLUMN pitch_title TEXT NOT NULL DEFAULT '';
    """,
    # Pins sorted by category (important, to visit, meeting point…).
    """
    ALTER TABLE pins ADD COLUMN category TEXT NOT NULL DEFAULT '';
    """,
    # A folder of this machine per kind of media (a photo library, a
    # folder of video projects…), else the project's media folder.
    """
    CREATE TABLE media_kind_roots (
        project_uuid TEXT NOT NULL,
        kind TEXT NOT NULL,
        path TEXT NOT NULL,
        PRIMARY KEY (project_uuid, kind)
    );
    """,
    # A person who asked not to be recognisable in the photos.
    """
    ALTER TABLE people ADD COLUMN anonymous INTEGER NOT NULL DEFAULT 0;
    """,
    # Travel documents and when they expire: those of a reportage (visa,
    # accreditation), and the reporter's own (passport, insurance…).
    """
    CREATE TABLE documents (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        kind TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        number TEXT NOT NULL DEFAULT '',
        expires TEXT NOT NULL DEFAULT '',
        notes TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT ''
    );
    CREATE TABLE personal_documents (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        number TEXT NOT NULL DEFAULT '',
        expires TEXT NOT NULL DEFAULT '',
        notes TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT ''
    );
    """,
    # A scan of a document: a file of the project's Files (its uuid), or
    # for one's own documents a file kept apart (its name).
    """
    ALTER TABLE documents ADD COLUMN scan TEXT NOT NULL DEFAULT '';
    ALTER TABLE personal_documents ADD COLUMN scan TEXT NOT NULL DEFAULT '';
    """,
    # Paper edits: sequences of sentences chosen in the transcripts.
    """
    CREATE TABLE sequences (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        title TEXT NOT NULL DEFAULT '',
        clips TEXT NOT NULL DEFAULT '[]',
        updated_at TEXT NOT NULL DEFAULT ''
    );
    """,
    # Who speaks each sentence of a transcript, and their names.
    """
    ALTER TABLE transcripts ADD COLUMN speakers TEXT NOT NULL DEFAULT '';
    """,
    # When this machine last read each media file whole, and what it
    # found (never synchronised: each machine checks its own disks).
    """
    CREATE TABLE media_checks (
        media_uuid TEXT PRIMARY KEY,
        size INTEGER NOT NULL,
        mtime_ns INTEGER NOT NULL,
        checked_at TEXT NOT NULL,
        state TEXT NOT NULL
    );
    """,
    # Media whose Place Carnet named once from the GPS (this machine): it
    # does not again, even if the reporter empties it on purpose.
    """
    CREATE TABLE media_places_named (media_uuid TEXT PRIMARY KEY);
    """,
    # The pictures a story needs (a shot list). The feature was taken out
    # (branch pause/shot-list): the table stays, unread, so that existing
    # databases still open and nothing is lost if it comes back.
    """
    CREATE TABLE shots (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        title TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT '',
        person TEXT NOT NULL DEFAULT '',
        place TEXT NOT NULL DEFAULT '',
        moment TEXT NOT NULL DEFAULT '',
        tag TEXT NOT NULL DEFAULT '',
        done INTEGER NOT NULL DEFAULT 0,
        position INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL DEFAULT ''
    );
    """,
    # The facts said or written, checked, in earlier versions: no longer
    # shown, kept, backed up and synchronised as they were.
    """
    CREATE TABLE fact_checks (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        state TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT ''
    );
    """,
    # 25: the language a person speaks (code), for the interpreter.
    """
    ALTER TABLE people ADD COLUMN language TEXT NOT NULL DEFAULT '';
    """,
    # 26: the faces found in a photo, and who they are (see `faces`).
    """
    CREATE TABLE media_faces (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        media_uuid TEXT NOT NULL,
        faces TEXT NOT NULL DEFAULT '[]',
        model TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX media_faces_media ON media_faces(media_uuid);
    """,
    # 27: the photo whose face is a person's picture (a media uuid; '':
    # the best rated one, see `faces_service.avatar_of`).
    """
    ALTER TABLE people ADD COLUMN avatar TEXT NOT NULL DEFAULT '';
    """,
    # 28: the files of a removed media (JSON list of `media.source_key`):
    # the watched media folder never takes them back.
    """
    ALTER TABLE deletions ADD COLUMN files TEXT NOT NULL DEFAULT '';
    """,
    # 29: what a folder or a note made by Carnet is for ('gps',
    # 'voice'…, see `roles`): found by it, never by its translated name.
    """
    ALTER TABLE folders ADD COLUMN role TEXT NOT NULL DEFAULT '';
    ALTER TABLE notes ADD COLUMN role TEXT NOT NULL DEFAULT '';
    """,
    # 30: how to reach a person, in three fields instead of one free
    # 'contact' (sorted by `_split_contacts`, then left empty).
    """
    ALTER TABLE people ADD COLUMN phone TEXT NOT NULL DEFAULT '';
    ALTER TABLE people ADD COLUMN email TEXT NOT NULL DEFAULT '';
    ALTER TABLE people ADD COLUMN social TEXT NOT NULL DEFAULT '';
    """,
    # 31: a person merged into another (two records of one person): the
    # uuid of the one kept, so that every machine merges them too.
    """
    ALTER TABLE deletions ADD COLUMN into_uuid TEXT NOT NULL DEFAULT '';
    """,
    # 32: what was last written into the file of each photo here (a
    # digest of its fields, see `metadata_writer`): what is missing or
    # out of date is written again, even after a crash or a disk away.
    # Of this computer only: never synchronised nor backed up.
    """
    CREATE TABLE metadata_written (
        uuid TEXT PRIMARY KEY,
        digest TEXT NOT NULL
    );
    """,
    # 33: the time of each file Carnet wrote (its mtime, in ns, as
    # JSON): a file changed since was changed by another program, whose
    # values are taken before writing, never written over.
    """
    ALTER TABLE metadata_written ADD COLUMN files TEXT NOT NULL
        DEFAULT '{}';
    """,
    # Where a media's position comes from ('' its file, a GPS, or not
    # known; 'track' a GPS track; 'hand' the map), and whether its Place
    # was named by Carnet from it (GeoNames) rather than written: a
    # position redone moves only what came from a track, and renames
    # only what Carnet named. Synchronised with the media.
    """
    ALTER TABLE media ADD COLUMN position_source TEXT NOT NULL DEFAULT '';
    ALTER TABLE media ADD COLUMN place_auto INTEGER NOT NULL DEFAULT 0;
    """,
    # What a JPEG says inside (JSON: its rating, label, keywords and
    # caption when last read): Carnet no longer writes there, so only
    # what another program changes in it since is taken.
    """
    ALTER TABLE metadata_written ADD COLUMN inside TEXT NOT NULL
        DEFAULT '';
    """,
    # A hard picture, blurred on the screen until asked for (never in its
    # file, nor in an export); a photo that is a note (a badge, a page),
    # and what was read in it (see `photo_notes`). Synchronised.
    """
    ALTER TABLE media ADD COLUMN veiled INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE media ADD COLUMN note TEXT NOT NULL DEFAULT '';
    ALTER TABLE media ADD COLUMN note_read TEXT NOT NULL DEFAULT '';
    """,
    # Walls: prints, sentences and slips of paper laid out in chapters
    # (JSON, see `wall`), whose places give the order of the story.
    """
    CREATE TABLE walls (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        title TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL DEFAULT '[]',
        updated_at TEXT NOT NULL DEFAULT ''
    );
    """,
    # What was heard in a video or a recording, and what the reporter
    # decided about it (JSON, see `sound_check`). Synchronised; its
    # levels every tenth of a second are kept by this computer only.
    """
    CREATE TABLE media_sounds (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        media_uuid TEXT NOT NULL,
        content TEXT NOT NULL DEFAULT '{}',
        state TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX media_sounds_media ON media_sounds(media_uuid);
    CREATE TABLE media_levels (
        media_uuid TEXT PRIMARY KEY,
        levels BLOB NOT NULL
    );
    """,
    # The damaged videos the reporter said to be fine, and how damaged they
    # were then (see `video_check`). Synchronised; what is found of a video
    # is not, it is about the copy of each computer.
    """
    CREATE TABLE media_videos (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        media_uuid TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT '',
        damage TEXT NOT NULL DEFAULT '',
        stops REAL NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX media_videos_media ON media_videos(media_uuid);
    """,
    # What was chosen in the rushes: kept or left, passages, markers and
    # the place of the recorder's sound (JSON, see `rushes`).
    # Synchronised.
    """
    CREATE TABLE media_rushes (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        media_uuid TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL DEFAULT '{}',
        updated_at TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX media_rushes_media ON media_rushes(media_uuid);
    """,
    # The walls are for photos only (see `_only_photos`); how someone
    # quoted on them signed goes too.
    """
    DELETE FROM local_settings WHERE key LIKE 'quote!_signs:%' ESCAPE '!';
    """,
    # The stories made in Derush with what was kept (JSON, see `story`).
    # Synchronised.
    """
    CREATE TABLE stories (
        id INTEGER PRIMARY KEY,
        uuid TEXT NOT NULL UNIQUE,
        project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE,
        title TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL DEFAULT '[]',
        updated_at TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX stories_project ON stories(project_id);
    """,
]

PHOTO_WALLS = 41            # the step that erased the papers of the walls


def _json_dict(text: str) -> dict:
    try:
        value = json.loads(text or '{}')
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def default_db_path() -> Path:
    """Where the database lives (`CARNET_DB` overrides it)."""
    override = os.environ.get('CARNET_DB')
    if override:
        return Path(override)
    data_home = os.environ.get('XDG_DATA_HOME')
    base = Path(data_home) if data_home else Path.home() / '.local' / 'share'
    return base / 'carnet' / 'carnet.db'


_clock_floor = ''


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


_STAMP_RE = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z')
CLOCK_TOLERANCE = timedelta(days=1)


def observe_time(stamp: str) -> None:
    """Remember a time seen (from another machine): what is changed here
    afterwards gets a later time, even if this computer's clock is late.

    Malformed times, and times more than a day ahead (a clock gone mad),
    are ignored: they would freeze every later change.
    """
    global _clock_floor
    if not stamp or not _STAMP_RE.fullmatch(stamp) or \
            stamp <= _clock_floor:
        return
    if stamp > _iso(datetime.now(timezone.utc) + CLOCK_TOLERANCE):
        return
    _clock_floor = stamp


def now_iso() -> str:
    """Current UTC time (millisecond precision), as stored in `updated_at`.

    The fixed width makes plain string comparison order times correctly.
    The time never goes back, nor before a time seen (`observe_time`):
    a change made after another is always more recent.
    """
    global _clock_floor
    now = _iso(datetime.now(timezone.utc))
    if now <= _clock_floor:
        floor = datetime.fromisoformat(_clock_floor.replace('Z', '+00:00'))
        now = _iso(floor + timedelta(milliseconds=1))
    _clock_floor = now
    return now


@dataclass
class Project:
    """A reportage and its metadata."""

    id: int | None
    title: str
    start_date: str | None = None   # ISO YYYY-MM-DD
    end_date: str | None = None
    summary: str = ''
    root_dir: str = ''
    naming_template: str = DEFAULT_NAMING_TEMPLATE
    cover_path: str = ''
    uuid: str = ''
    updated_at: str = ''            # anything in the project changed
    places: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    # Where imported media go, inside the machine's media folder ('' for
    # the default, see `media.DEFAULT_TEMPLATES`).
    photo_template: str = ''
    video_template: str = ''
    audio_template: str = ''
    meta_updated_at: str = ''       # the project's own fields changed
    currency: str = ''              # budget reference ('' for the default)
    pitch_title: str = ''           # of the PDF for editors ('' = title)
    # code -> {'rate': reference units for 1 unit, 'date', 'source'}
    exchange_rates: dict = field(default_factory=dict)

    def template(self, kind: str) -> str:
        return getattr(self, f'{kind}_template', '')

    @property
    def period(self) -> str:
        """Human readable field work period, or '' when undated."""
        if (self.start_date and self.end_date
                and self.end_date != self.start_date):
            return f'{self.start_date} → {self.end_date}'
        return self.start_date or self.end_date or ''

    def status(self, today: date | None = None) -> str:
        """One of IN_PROGRESS, UPCOMING, FINISHED or UNDATED.

        A project without an end date counts as in progress from its
        start date on.
        """
        today_iso = (today or date.today()).isoformat()
        if not self.start_date:
            return UNDATED
        if self.start_date > today_iso:
            return UPCOMING
        if self.end_date and self.end_date < today_iso:
            return FINISHED
        return IN_PROGRESS

    def sort_key(self, today: date | None = None) -> tuple[int, int, int]:
        """Order: in progress, upcoming (soonest first), finished, undated."""
        status = self.status(today)
        identifier = self.id or 0
        if status == UNDATED:
            return (3, 0, -identifier)
        start = date.fromisoformat(self.start_date).toordinal()
        if status == IN_PROGRESS:
            return (0, -start, -identifier)
        if status == UPCOMING:
            return (1, start, identifier)
        end = date.fromisoformat(self.end_date or self.start_date)
        return (2, -end.toordinal(), -identifier)


@dataclass
class AgendaItem:
    """An event (on a day, maybe at a time) or a task (maybe due a day)."""

    id: int | None
    project_id: int
    kind: str                       # EVENT or TASK
    title: str
    day: str | None = None          # ISO date
    start_time: str | None = None   # HH:MM; None for the whole day
    end_time: str | None = None
    location: str = ''
    details: str = ''
    done: bool = False              # tasks only
    uuid: str = ''
    updated_at: str = ''

    def sort_key(self) -> tuple:
        """By day (undated last), whole day first, then by time."""
        return (self.day is None, self.day or '', self.start_time or '',
                self.title.casefold())


@dataclass
class Transaction:
    """An expense or an income, in minor units (cents) of its currency."""

    id: int | None
    project_id: int
    kind: str                       # EXPENSE or INCOME
    day: str | None
    category: str
    label: str
    amount: int                     # always positive; `kind` gives the sign
    currency: str = 'EUR'
    notes: str = ''
    uuid: str = ''
    updated_at: str = ''
    receipt: str = ''               # uuid of a file of the project

    @property
    def signed_amount(self) -> int:
        return self.amount if self.kind == INCOME else -self.amount


@dataclass
class Note:
    """A note of the reporter, attached to a day of the reportage."""

    id: int | None
    project_id: int
    day: str | None
    title: str = ''
    body: str = ''
    created_at: str = ''
    updated_at: str = ''
    uuid: str = ''
    body_format: str = 'text'       # 'markdown' or 'text' (see richtext)
    role: str = ''                  # made by Carnet for… (see `roles`)


@dataclass
class Folder:
    """A folder of the project's files (None parent: at the top)."""

    id: int | None
    project_id: int
    parent_id: int | None
    name: str
    uuid: str = ''
    updated_at: str = ''
    role: str = ''                  # made by Carnet for… (see `roles`)


@dataclass
class StoredFile:
    """A document kept by Carnet, copied into its data folder.

    `stored_name` is relative to `Database.files_dir`, so the data folder
    can move (to another disk, another computer).
    """

    id: int | None
    project_id: int
    folder_id: int | None
    name: str
    stored_name: str
    original_name: str = ''
    mime: str = ''
    size: int = 0
    added_at: str = ''
    uuid: str = ''
    tags: list[str] = field(default_factory=list)
    updated_at: str = ''


@dataclass
class Pin:
    """A place marked on the map of a project."""

    id: int | None
    project_id: int
    latitude: float
    longitude: float
    title: str = ''
    notes: str = ''
    uuid: str = ''
    updated_at: str = ''
    category: str = ''          # map_page.PIN_CATEGORIES ('' a place)


@dataclass
class Document:
    """A travel document of a reportage (visa, accreditation…)."""

    id: int | None
    project_id: int
    kind: str = ''              # documents.KINDS
    title: str = ''
    number: str = ''
    expires: str = ''           # ISO date, '' if it does not
    notes: str = ''
    uuid: str = ''
    updated_at: str = ''
    scan: str = ''              # uuid of a file of the project's Files


@dataclass
class PersonalDocument:
    """One of the reporter's own documents (passport, insurance…),
    shared by every reportage."""

    id: int | None
    kind: str = ''
    title: str = ''
    number: str = ''
    expires: str = ''
    notes: str = ''
    uuid: str = ''
    updated_at: str = ''
    scan: str = ''              # name of its scan (`personal_scan`)


@dataclass
class FactCheck:
    """What the reporter found of a sentence to check, in an earlier
    version (its uuid is the sentence's key): kept, no longer shown."""

    id: int | None
    project_id: int
    state: str = ''             # 'checked', 'wrong', … or ''
    note: str = ''
    uuid: str = ''
    updated_at: str = ''


@dataclass
class Clip:
    """A piece of a recording in a paper edit."""

    media: str                  # uuid of the media
    start: int                  # ms
    end: int                    # ms
    text: str = ''              # what is said (as it was shown)
    who: str = ''               # who says it (a speaker), if known


@dataclass
class Sequence:
    """A paper edit: sentences of the interviews, in the order of the
    story. `clips` is JSON: [{media, start, end, text}, …]."""

    id: int | None
    project_id: int
    title: str = ''
    clips: str = '[]'
    uuid: str = ''
    updated_at: str = ''

    def parts(self) -> list[Clip]:
        """The clips, those that are not well formed left out."""
        try:
            data = json.loads(self.clips)
        except ValueError:
            return []
        found = []
        for item in data if isinstance(data, list) else []:
            try:
                clip = Clip(str(item['media']), int(item['start']),
                            int(item['end']), str(item.get('text', '')),
                            str(item.get('who', '')))
            except (KeyError, TypeError, ValueError):
                continue
            if clip.media and 0 <= clip.start < clip.end:
                found.append(clip)
        return found

    def set_parts(self, clips: list[Clip]) -> None:
        self.clips = json.dumps([clip.__dict__ for clip in clips],
                                ensure_ascii=False)


@dataclass
class Wall:
    """A wall of prints: `content` is JSON, read by `wall.parse`."""

    id: int | None
    project_id: int
    title: str = ''
    content: str = '[]'
    uuid: str = ''
    updated_at: str = ''


@dataclass
class Story:
    """A story of Derush: `content` is JSON, read by `story.parse`."""

    id: int | None
    project_id: int
    title: str = ''
    content: str = '[]'
    uuid: str = ''
    updated_at: str = ''


@dataclass
class Transcript:
    """What is said in a sound or video, in timed segments.

    Its uuid comes from the media's (`transcript_uuid`), so that two
    computers transcribing the same interview write the same record.
    `segments` is JSON: [[start ms, end ms, text], …].
    """

    id: int | None
    project_id: int
    media_uuid: str
    language: str = ''
    model: str = ''
    segments: str = '[]'
    uuid: str = ''
    updated_at: str = ''
    # JSON {"language": "fr", "texts": [one per segment]}, or ''
    translation: str = ''
    # JSON {"labels": [speaker per segment, -1 unknown], "names":
    # {"0": "Amadou Issa"}}, or ''
    speakers: str = ''

    def parts(self) -> list[tuple[int, int, str]]:
        """The segments, those that are not well formed left out."""
        try:
            data = json.loads(self.segments)
        except ValueError:
            return []
        found = []
        for part in data if isinstance(data, list) else []:
            if isinstance(part, list) and len(part) == 3 and \
                    all(isinstance(n, int) for n in part[:2]) and \
                    isinstance(part[2], str):
                found.append((part[0], part[1], part[2]))
        return found

    def set_parts(self, parts: Iterable[tuple[int, int, str]]) -> None:
        self.segments = json.dumps([[int(a), int(b), str(t)]
                                    for a, b, t in parts],
                                   ensure_ascii=False)

    @property
    def text(self) -> str:
        return ' '.join(text.strip() for _a, _b, text in self.parts())

    def translated(self) -> tuple[str, list[str]] | None:
        """(language, one text per segment), if it was translated and
        still matches the segments."""
        try:
            data = json.loads(self.translation) if self.translation else {}
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        texts = data.get('texts')
        language = data.get('language')
        if not isinstance(language, str) or not isinstance(texts, list) \
                or len(texts) != len(self.parts()) \
                or not all(isinstance(t, str) for t in texts):
            return None
        return language, texts

    def set_translation(self, language: str, texts: list[str]) -> None:
        self.translation = json.dumps(
            {'language': language, 'texts': list(texts)},
            ensure_ascii=False) if texts else ''

    def speaker_labels(self) -> list[int] | None:
        """The speaker of each segment (-1: unknown), if they were
        recognised and still match the segments."""
        try:
            data = json.loads(self.speakers) if self.speakers else {}
        except ValueError:
            return None
        labels = data.get('labels') if isinstance(data, dict) else None
        if not isinstance(labels, list) or \
                len(labels) != len(self.parts()) or \
                not all(isinstance(n, int) for n in labels):
            return None
        return labels

    def speaker_names(self) -> dict[int, str]:
        """The names given to the speakers."""
        try:
            data = json.loads(self.speakers) if self.speakers else {}
            names = data.get('names', {}) if isinstance(data, dict) else {}
            return {int(k): str(v) for k, v in names.items() if v}
        except (ValueError, AttributeError, TypeError):
            return {}

    def set_speakers(self, labels: list[int] | None,
                     names: dict[int, str] | None = None) -> None:
        if labels is None:
            self.speakers = ''
            return
        self.speakers = json.dumps(
            {'labels': list(labels),
             'names': {str(k): v for k, v in (names or {}).items() if v}},
            ensure_ascii=False)

    def speaker_of(self, index: int) -> str:
        """Who says segment `index`: a name, 'Speaker 2', or ''."""
        labels = self.speaker_labels()
        if labels is None or not 0 <= index < len(labels) or \
                labels[index] < 0:
            return ''
        label = labels[index]
        from gettext import gettext as _
        return self.speaker_names().get(label) or \
            _('Speaker %d') % (label + 1)


# Where a media's position comes from (`Media.position_source`): '' is
# its file (a GPS in the camera or the phone) or not known.
TRACK, HAND = 'track', 'hand'
POSITION_SOURCES = ('', TRACK, HAND)

# A photo that is a note (`Media.note`): '' it is not known to be one,
# FOUND Carnet read names in it (to be checked), NOTE the reporter said
# so, NOT_NOTE they said it is not.
FOUND, NOTE, NOT_NOTE = 'found', 'note', 'no'
NOTE_STATES = ('', FOUND, NOTE, NOT_NOTE)


@dataclass
class MediaFaces:
    """The faces found in a photo (`faces.parse` reads them), by the
    models named in `model`. Its uuid comes from the media's
    (`faces_uuid`): two computers looking at the same photo write the
    same record."""

    id: int | None
    project_id: int
    media_uuid: str
    faces: str = '[]'
    model: str = ''
    uuid: str = ''
    updated_at: str = ''


@dataclass
class MediaSound:
    """What was heard in a video or a recording (`sound_check.parse`
    reads `content`), and what the reporter decided about it (`state`,
    see `sound_check.STATES`). Its uuid comes from the media's."""

    id: int | None
    project_id: int
    media_uuid: str
    content: str = '{}'
    state: str = ''
    uuid: str = ''
    updated_at: str = ''


@dataclass
class MediaVideo:
    """What the reporter decided about a damaged video (`state`: '' or
    'fine'), its `damage` then (see `video_check`) and where its pictures
    stopped. Its uuid comes from the media's."""

    id: int | None
    project_id: int
    media_uuid: str
    state: str = ''
    damage: str = ''
    stops: float = 0.0
    uuid: str = ''
    updated_at: str = ''


@dataclass
class MediaRush:
    """What the reporter chose in a video or a sound (`state`: '', 'kept'
    or 'left'; `rushes.parse` reads `content`). Its uuid comes from the
    media's."""

    id: int | None
    project_id: int
    media_uuid: str
    state: str = ''
    content: str = '{}'
    uuid: str = ''
    updated_at: str = ''


def _project_folder_ok(project_uuid: str) -> bool:
    """Whether a project's files can be kept in `files/<project_uuid>`
    (never `files/personal`, nor a path)."""
    return valid_id(project_uuid) and project_uuid != 'personal'


def faces_uuid(media_uuid: str) -> str:
    """The uuid of the faces of a media (the same everywhere)."""
    return hashlib.blake2b(f'faces:{media_uuid}'.encode(),
                           digest_size=16).hexdigest()


def sound_uuid(media_uuid: str) -> str:
    """The uuid of what was heard in a media (the same everywhere)."""
    return hashlib.blake2b(f'sound:{media_uuid}'.encode(),
                           digest_size=16).hexdigest()


def video_uuid(media_uuid: str) -> str:
    """The uuid of what was decided about a video (the same
    everywhere)."""
    return hashlib.blake2b(f'video:{media_uuid}'.encode(),
                           digest_size=16).hexdigest()


def rush_uuid(media_uuid: str) -> str:
    """The uuid of what was chosen in a media (the same everywhere)."""
    return hashlib.blake2b(f'rush:{media_uuid}'.encode(),
                           digest_size=16).hexdigest()


def transcript_uuid(media_uuid: str) -> str:
    """The uuid of the transcript of a media (the same everywhere)."""
    return hashlib.blake2b(f'transcript:{media_uuid}'.encode(),
                           digest_size=16).hexdigest()


def safe_filename(name: str) -> str:
    """The last part of a file name, usable on any common file system."""
    name = name.replace('\\', '/').rpartition('/')[2].strip()
    name = ''.join('_' if ch in '<>:"|?*' or ord(ch) < 32 else ch
                   for ch in name).strip(' .')
    if len(name.encode()) > 200:
        stem, dot, extension = name.rpartition('.')
        if not dot or len(extension) > 10:
            stem, extension = name, ''
        while len(f'{stem}.{extension}'.encode()) > 200:
            stem = stem[:-1]
        name = f'{stem}.{extension}' if extension else stem
    return name or 'file'


@dataclass
class Media:
    """A photo, video or sound of a project.

    The file is `rel_path` inside the media folder of the machine (see
    `Database.media_root`): it may be missing on a machine that did not
    import it. `source_key` identifies the file on the memory card, so
    that it is not imported twice. `captured_at` is the local time the
    camera recorded ('YYYY-MM-DDTHH:MM:SS').
    """

    id: int | None
    project_id: int
    kind: str
    rel_path: str
    original_name: str
    size: int
    source_key: str
    checksum: str = ''
    captured_at: str = ''
    imported_at: str = ''
    camera: str = ''
    lens: str = ''
    width: int = 0
    height: int = 0
    duration: float = 0.0
    latitude: float | None = None
    longitude: float | None = None
    caption: str = ''
    place: str = ''
    category: str = ''
    rating: int = 0
    uuid: str = ''
    tags: list[str] = field(default_factory=list)
    people: list[int] = field(default_factory=list)   # person ids
    updated_at: str = ''
    label: str = ''                 # colour label ('' or LABELS)
    position_source: str = ''       # '' (file, GPS), TRACK or HAND
    place_auto: bool = False        # Place named by Carnet (GeoNames)
    veiled: bool = False            # blurred on the screen
    note: str = ''                  # one of NOTE_STATES
    note_read: str = ''             # what was read (see `photo_notes`)

    def __post_init__(self) -> None:
        self.place_auto = bool(self.place_auto)     # 0/1 in SQLite
        self.veiled = bool(self.veiled)

    @property
    def is_note(self) -> bool:
        """A note, not a picture: never sorted nor exported. One only
        found by Carnet stays a photo until the reporter says so."""
        return self.note == NOTE

    @property
    def day(self) -> str:
        """The ISO day it was taken ('' if unknown)."""
        return self.captured_at[:10]


# What the two files of a RAW+JPEG photo have in common (what goes
# together, by what tells whether it is given).
SHARED_BY_PAIR = (
    ('caption',), ('place', 'place_auto'), ('category',), ('rating',),
    ('label',), ('latitude', 'longitude', 'position_source'), ('tags',),
    ('people',), ('veiled',), ('note', 'note_read'))


def _columns(cls: type) -> list[str]:
    """The table columns of a record class (all but `id` and links)."""
    return [f.name for f in fields(cls)
            if f.name not in ('id', 'tags', 'people')]


class Database:
    """The SQLite connection and every query Carnet needs."""

    def __init__(self, path: str | Path):
        self.path = None if str(path) == ':memory:' else Path(path)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path or ':memory:', timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('PRAGMA foreign_keys = ON')
        self._migrate()
        for table, column in (('projects', 'updated_at'),
                              ('deletions', 'deleted_at'),
                              ('people', 'updated_at')):
            row = self.conn.execute(
                f'SELECT max({column}) FROM {table}').fetchone()
            observe_time(row[0] or '')

    def close(self) -> None:
        self.conn.close()

    def _migrate(self) -> None:
        version = self.conn.execute('PRAGMA user_version').fetchone()[0]
        for index in range(version, len(MIGRATIONS)):
            self.conn.executescript(
                f'BEGIN;{MIGRATIONS[index]}'
                f'PRAGMA user_version = {index + 1};COMMIT;')
            if index + 1 == 30:
                self._split_contacts()
            if index + 1 == PHOTO_WALLS:
                self._only_photos()

    def _only_photos(self) -> None:
        """The sentences and slips of paper of the walls, erased. A wall
        that had some is new for the other computers."""
        from . import wall
        found = [row for row in self.conn.execute(
            'SELECT id, content FROM walls') if not wall.only_photos(
                row['content'])]
        if not found:
            return
        with self.conn:
            for row in found:
                self.conn.execute(
                    'UPDATE walls SET content = ?, updated_at = ? '
                    'WHERE id = ?', (wall.dump(wall.parse(row['content'])),
                                     now_iso(), row['id']))
        # Nothing of them is left in the file either.
        with contextlib.suppress(sqlite3.OperationalError):
            self.conn.execute('VACUUM')
            self.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')

    def _split_contacts(self) -> None:
        """The free 'contact' of every person sorted into phone, e-mail
        and social (what fits none of them goes to the notes); their times
        are kept: every machine sorts its own the same way."""
        with self.conn:
            for row in self.conn.execute(
                    "SELECT id, contact, notes FROM people "
                    "WHERE contact != ''").fetchall():
                found = split_contact(row['contact'])
                self.conn.execute(
                    "UPDATE people SET phone = ?, email = ?, social = ?, "
                    "notes = ?, contact = '' WHERE id = ?",
                    (found['phone'], found['email'], found['social'],
                     with_rest(row['notes'], found['rest']), row['id']))

    # -- covers -----------------------------------------------------------

    @property
    def covers_dir(self) -> Path | None:
        """Folder holding the cover images (None for in-memory databases)."""
        return None if self.path is None else self.path.parent / 'covers'

    def new_cover_path(self, extension: str = '.jpg') -> Path:
        """A fresh, unused path inside the covers folder."""
        if self.covers_dir is None:
            raise OSError('this database has no cover storage')
        self.covers_dir.mkdir(parents=True, exist_ok=True)
        return self.covers_dir / f'{uuid4().hex}{extension}'

    def remove_cover(self, path: str | Path | None) -> None:
        """Delete a stored cover; files outside the covers folder are safe."""
        if not path or self.covers_dir is None:
            return
        target = Path(path)
        try:
            if target.resolve().parent == self.covers_dir.resolve():
                target.unlink(missing_ok=True)
        except OSError:
            pass

    # -- projects ---------------------------------------------------------

    def _load(self, row: sqlite3.Row) -> Project:
        pid = row['id']
        places = [r['name'] for r in self.conn.execute(
            'SELECT p.name FROM places p '
            'JOIN project_places l ON l.place_id = p.id '
            'WHERE l.project_id = ? ORDER BY p.name', (pid,))]
        tags = [r['name'] for r in self.conn.execute(
            'SELECT t.name FROM tags t '
            'JOIN project_tags l ON l.tag_id = t.id '
            'WHERE l.project_id = ? ORDER BY t.name', (pid,))]
        return Project(
            id=pid, title=row['title'], start_date=row['start_date'],
            end_date=row['end_date'], summary=row['summary'],
            root_dir=row['root_dir'], naming_template=row['naming_template'],
            cover_path=row['cover_path'], uuid=row['uuid'] or '',
            updated_at=row['updated_at'], places=places, tags=tags,
            photo_template=row['photo_template'],
            video_template=row['video_template'],
            audio_template=row['audio_template'],
            meta_updated_at=row['meta_updated_at'],
            currency=row['currency'],
            exchange_rates=_json_dict(row['exchange_rates']),
            pitch_title=row['pitch_title'])

    def _link_names(self, project_id: int, names: Iterable[str],
                    table: str, link_table: str, link_column: str) -> None:
        # Table and column names are internal constants, never user input.
        self.conn.execute(
            f'DELETE FROM {link_table} WHERE project_id = ?', (project_id,))
        for name in unique_names(names):
            self.conn.execute(
                f'INSERT OR IGNORE INTO {table} (name) VALUES (?)', (name,))
            row = self.conn.execute(
                f'SELECT id FROM {table} WHERE name = ?', (name,)).fetchone()
            self.conn.execute(
                f'INSERT OR IGNORE INTO {link_table} '
                f'(project_id, {link_column}) VALUES (?, ?)',
                (project_id, row['id']))

    def save_project(self, project: Project, *, touch: bool = True,
                     person_links: PersonLinks | None = None) -> Project:
        """Insert (id is None) or update a project, places and tags included.

        `touch` refreshes `updated_at`; backups being imported keep theirs.
        `person_links` (person id, role) replaces the project's people.
        """
        if not project.uuid:
            project.uuid = uuid4().hex
        if touch or not project.updated_at:
            project.updated_at = now_iso()
        if touch or not project.meta_updated_at:
            project.meta_updated_at = project.updated_at
        values = (project.title.strip(), project.start_date, project.end_date,
                  project.summary, project.root_dir, project.naming_template,
                  project.cover_path, project.uuid, project.updated_at,
                  project.photo_template, project.video_template,
                  project.audio_template, project.meta_updated_at,
                  project.currency, json.dumps(project.exchange_rates,
                                               sort_keys=True),
                  project.pitch_title)
        with self.conn:
            if project.id is None:
                cursor = self.conn.execute(
                    'INSERT INTO projects (title, start_date, end_date, '
                    'summary, root_dir, naming_template, cover_path, uuid, '
                    'updated_at, photo_template, video_template, '
                    'audio_template, meta_updated_at, currency, '
                    'exchange_rates, pitch_title) VALUES '
                    '(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    values)
                project.id = cursor.lastrowid
            else:
                self.conn.execute(
                    'UPDATE projects SET title = ?, start_date = ?, '
                    'end_date = ?, summary = ?, root_dir = ?, '
                    'naming_template = ?, cover_path = ?, uuid = ?, '
                    'updated_at = ?, photo_template = ?, '
                    'video_template = ?, audio_template = ?, '
                    'meta_updated_at = ?, currency = ?, exchange_rates = ?, '
                    'pitch_title = ? WHERE id = ?', values + (project.id,))
            self._link_names(project.id, project.places, 'places',
                             'project_places', 'place_id')
            self._link_names(project.id, project.tags, 'tags',
                             'project_tags', 'tag_id')
            if person_links is not None:
                self.conn.execute(
                    'DELETE FROM project_people WHERE project_id = ?',
                    (project.id,))
                for person_id, role in person_links:
                    self.conn.execute(
                        'INSERT OR REPLACE INTO project_people '
                        '(project_id, person_id, role) VALUES (?, ?, ?)',
                        (project.id, person_id, role))
        return project

    def set_pitch(self, project_id: int, title: str, text: str) -> None:
        """The title and text of the PDF offered to editors (the text is
        the project's summary)."""
        with self.conn:
            self.conn.execute(
                'UPDATE projects SET pitch_title = ?, summary = ? '
                'WHERE id = ?', (title, text, project_id))
            self._touch(project_id, meta=True)

    def set_summary(self, project_id: int, summary: str) -> None:
        with self.conn:
            self.conn.execute('UPDATE projects SET summary = ? WHERE id = ?',
                              (summary, project_id))
            self._touch(project_id, meta=True)

    def get_project(self, project_id: int) -> Project | None:
        row = self.conn.execute(
            'SELECT * FROM projects WHERE id = ?', (project_id,)).fetchone()
        return self._load(row) if row else None

    def find_project_by_uuid(self, uuid: str) -> Project | None:
        row = self.conn.execute(
            'SELECT * FROM projects WHERE uuid = ?', (uuid,)).fetchone()
        return self._load(row) if row else None

    def list_projects(self) -> list[Project]:
        rows = self.conn.execute('SELECT * FROM projects ORDER BY id')
        return [self._load(row) for row in rows.fetchall()]

    def active_projects(self, day: str) -> list[Project]:
        """Projects in progress on `day` (ISO date).

        That includes started projects that have no end date yet.
        """
        rows = self.conn.execute(
            'SELECT * FROM projects WHERE start_date IS NOT NULL '
            'AND start_date <= ? AND (end_date IS NULL OR end_date >= ?) '
            'ORDER BY start_date DESC, id DESC', (day, day))
        return [self._load(row) for row in rows.fetchall()]

    def delete_project(self, project_id: int,
                       deleted_at: str | None = None,
                       remember: bool = True) -> None:
        """Delete a project, with everything recorded and stored inside.

        The deletion is remembered for the other machines, unless
        `remember` is false (a project put away in border mode is only
        removed from this machine).
        """
        project = self.get_project(project_id)
        with self.conn:
            if project is not None and remember:
                self._bury('project', project.uuid, project.uuid,
                           deleted_at)
            self._forget_levels(project_id)
            self.conn.execute(
                'DELETE FROM projects WHERE id = ?', (project_id,))
        if project is not None:
            self._remove_project_files(project.uuid)

    def _touch(self, project_id: int, meta: bool = False) -> None:
        """Mark a project as modified now (and its own fields if `meta`);
        the caller commits."""
        now = now_iso()
        self.conn.execute('UPDATE projects SET updated_at = ? WHERE id = ?',
                          (now, project_id))
        if meta:
            self.conn.execute(
                'UPDATE projects SET meta_updated_at = ? WHERE id = ?',
                (now, project_id))

    # -- deletions and settings of this machine ---------------------------

    def _bury(self, kind: str, uuid: str, project_uuid: str,
              deleted_at: str | None = None,
              files: Iterable[str] = (), into: str = '') -> None:
        """Remember that a record was deleted (and, for a media, the
        `source_key`s of its file; for a person merged into another, the
        uuid of that one); the caller commits."""
        files = sorted(set(files))
        self.conn.execute(
            'INSERT OR REPLACE INTO deletions (uuid, kind, project_uuid, '
            'deleted_at, files, into_uuid) VALUES (?, ?, ?, ?, ?, ?)',
            (uuid, kind, project_uuid, deleted_at or now_iso(),
             json.dumps(files) if files else '', into))

    def removed_files(self, project_uuid: str) -> set[str]:
        """The `source_key`s of the files of media removed from a
        project, here or on another computer."""
        found: set[str] = set()
        for row in self.conn.execute(
                "SELECT files FROM deletions WHERE kind = 'media' AND "
                "project_uuid = ? AND files != ''", (project_uuid,)):
            try:
                keys = json.loads(row['files'])
            except ValueError:
                continue
            if isinstance(keys, list):
                found.update(k for k in keys if isinstance(k, str))
        return found

    def deletions(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            'SELECT * FROM deletions ORDER BY deleted_at').fetchall()

    def deleted_at(self, uuid: str) -> str:
        row = self.conn.execute(
            'SELECT deleted_at FROM deletions WHERE uuid = ?',
            (uuid,)).fetchone()
        return row['deleted_at'] if row else ''

    def hidden_projects(self) -> set[str]:
        """Projects put away in border mode on this machine (uuids)."""
        try:
            return set(json.loads(self.get_setting('hidden_projects',
                                                   '[]')))
        except (ValueError, TypeError):
            return set()

    def set_hidden(self, project_uuid: str, hidden: bool) -> None:
        uuids = self.hidden_projects()
        if hidden:
            uuids.add(project_uuid)
        else:
            uuids.discard(project_uuid)
        self.set_setting('hidden_projects', json.dumps(sorted(uuids)))

    def forget_media_places(self, project_uuid: str,
                            media_uuids: Iterable[str]) -> None:
        """Forget where a project's media are on this machine."""
        uuids = list(media_uuids)
        with self.conn:
            self.conn.execute('DELETE FROM media_roots WHERE project_uuid = ?',
                              (project_uuid,))
            self.conn.execute(
                'DELETE FROM media_kind_roots WHERE project_uuid = ?',
                (project_uuid,))
            self.conn.executemany(
                'DELETE FROM media_paths WHERE media_uuid = ?',
                [(uuid,) for uuid in uuids])

    def get_setting(self, key: str, default: str = '') -> str:
        """A setting of this machine (never exported nor synchronised)."""
        row = self.conn.execute(
            'SELECT value FROM local_settings WHERE key = ?',
            (key,)).fetchone()
        return row['value'] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                'INSERT OR REPLACE INTO local_settings (key, value) '
                'VALUES (?, ?)', (key, value))

    # -- tags and places --------------------------------------------------

    def tag_names(self) -> list[str]:
        """Every tag already used, for autocompletion."""
        rows = self.conn.execute('SELECT name FROM tags ORDER BY name')
        return [row['name'] for row in rows]

    def place_names(self) -> list[str]:
        """Every place already used, for autocompletion."""
        rows = self.conn.execute('SELECT name FROM places ORDER BY name')
        return [row['name'] for row in rows]

    def complete_place(self, name: str, kind: str | None = None,
                       parent: str | None = None,
                       latitude: float | None = None,
                       longitude: float | None = None) -> None:
        """Give a place what is known of it (from a backup): only what it
        lacks here, never over what is already set."""
        name = name.strip()
        if not name:
            return
        with self.conn:
            self.conn.execute('INSERT OR IGNORE INTO places (name) '
                              'VALUES (?)', (name,))
            parent_id = None
            if parent and parent.strip() and \
                    parent.strip().casefold() != name.casefold():
                self.conn.execute('INSERT OR IGNORE INTO places (name) '
                                  'VALUES (?)', (parent.strip(),))
                parent_id = self.conn.execute(
                    'SELECT id FROM places WHERE name = ?',
                    (parent.strip(),)).fetchone()['id']
            self.conn.execute(
                'UPDATE places SET kind = COALESCE(kind, ?), '
                'parent_id = COALESCE(parent_id, ?), '
                'latitude = COALESCE(latitude, ?), '
                'longitude = COALESCE(longitude, ?) WHERE name = ?',
                (kind or None, parent_id, latitude, longitude, name))

    def list_places(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            'SELECT p.name, p.kind, parent.name AS parent, '
            'p.latitude, p.longitude FROM places p '
            'LEFT JOIN places parent ON parent.id = p.parent_id '
            'ORDER BY p.name').fetchall()

    # -- people (collaborators) -------------------------------------------

    def add_person(self, name: str, role: str = '', notes: str = '', *,
                   phone: str = '', email: str = '',
                   social: str = '') -> int:
        with self.conn:
            cursor = self.conn.execute(
                'INSERT INTO people (name, role, phone, email, social, '
                'notes, uuid, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (name.strip(), role, phone, email, social, notes,
                 uuid4().hex, now_iso()))
        return cursor.lastrowid

    def person_updated_at(self, uuid: str) -> str | None:
        """When a person was last changed here (None: unknown here)."""
        row = self.conn.execute('SELECT updated_at FROM people WHERE uuid = ?',
                                (uuid,)).fetchone()
        return row['updated_at'] if row else None

    def person_id(self, uuid: str) -> int | None:
        row = self.conn.execute('SELECT id FROM people WHERE uuid = ?',
                                (uuid,)).fetchone()
        return row['id'] if row else None

    def person_uuid(self, person_id: int) -> str:
        row = self.conn.execute('SELECT uuid FROM people WHERE id = ?',
                                (person_id,)).fetchone()
        return row['uuid'] if row else ''

    def set_project_times(self, project_id: int, updated_at: str,
                          meta_updated_at: str) -> None:
        """The times of a project, set once it is whole (a restored
        backup)."""
        with self.conn:
            self.conn.execute(
                'UPDATE projects SET updated_at = ?, meta_updated_at = ? '
                'WHERE id = ?', (updated_at, meta_updated_at, project_id))

    def renew_project(self, project_id: int) -> None:
        """A project brought back as it was kept (a deleted one, an older
        version): no longer deleted, and it and everything in it changed
        now, so that every computer takes it as it is here."""
        project = self.get_project(project_id)
        if project is None:
            return
        now = now_iso()
        with self.conn:
            self.conn.execute(
                "DELETE FROM deletions WHERE uuid = ? AND kind = 'project'",
                (project.uuid,))
            for (table,) in self.conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall():
                columns = {row[1] for row in self.conn.execute(
                    f'PRAGMA table_info("{table}")')}
                if table != 'projects' and \
                        {'project_id', 'updated_at'} <= columns:
                    self.conn.execute(
                        f'UPDATE "{table}" SET updated_at = ? '
                        'WHERE project_id = ?', (now, project_id))
            self.conn.execute(
                'UPDATE projects SET updated_at = ?, meta_updated_at = ? '
                'WHERE id = ?', (now, now, project_id))

    def upsert_person(self, uuid: str, name: str, role: str = '',
                      notes: str = '', updated_at: str = '',
                      anonymous: bool | None = None,
                      language: str | None = None,
                      avatar: str | None = None, *, phone: str = '',
                      email: str = '', social: str = '') -> int:
        """Create or update the person identified by `uuid` (`anonymous`,
        `language`, `avatar` None: as it was)."""
        updated_at = updated_at or now_iso()
        with self.conn:
            row = self.conn.execute(
                'SELECT id, anonymous FROM people WHERE uuid = ?',
                (uuid,)).fetchone()
            if row:
                hidden = row['anonymous'] if anonymous is None \
                    else int(anonymous)
                self.conn.execute(
                    'UPDATE people SET name = ?, role = ?, phone = ?, '
                    'email = ?, social = ?, '
                    'notes = ?, updated_at = ?, anonymous = ?, '
                    'language = COALESCE(?, language), '
                    'avatar = COALESCE(?, avatar) WHERE id = ?',
                    (name.strip(), role, phone, email, social, notes,
                     updated_at, hidden, language, avatar, row['id']))
                return row['id']
            cursor = self.conn.execute(
                'INSERT INTO people (name, role, phone, email, social, '
                'notes, uuid, updated_at, anonymous, language, avatar) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (name.strip(), role, phone, email, social, notes, uuid,
                 updated_at, int(bool(anonymous)), language or '',
                 avatar or ''))
        return cursor.lastrowid

    def set_person_avatar(self, person_id: int, media_uuid: str) -> None:
        """The photo whose face is the person's picture ('': the best
        rated one)."""
        with self.conn:
            self.conn.execute(
                'UPDATE people SET avatar = ?, updated_at = ? WHERE id = ?',
                (media_uuid, now_iso(), person_id))
            for row in self.conn.execute(
                    'SELECT project_id FROM project_people '
                    'WHERE person_id = ?', (person_id,)).fetchall():
                self._touch(row['project_id'])

    def media_by_uuid(self, uuid: str) -> Media | None:
        return self.record_by_uuid(Media, 'media', uuid)

    def set_person_language(self, person_id: int, language: str) -> None:
        """The language a person speaks, learnt from the interpreter."""
        with self.conn:
            changed = self.conn.execute(
                'UPDATE people SET language = ?, updated_at = ? '
                'WHERE id = ? AND language != ?',
                (language, now_iso(), person_id, language)).rowcount
            if changed:
                for row in self.conn.execute(
                        'SELECT project_id FROM project_people '
                        'WHERE person_id = ?', (person_id,)).fetchall():
                    self._touch(row['project_id'])

    def anonymous_people(self) -> set[int]:
        """The ids of the people who asked for anonymity."""
        return {row['id'] for row in self.conn.execute(
            'SELECT id FROM people WHERE anonymous = 1')}

    def list_people(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            'SELECT * FROM people ORDER BY name').fetchall()

    def link_person(self, project_id: int, person_id: int,
                    role: str = '') -> None:
        with self.conn:
            self.conn.execute(
                'INSERT OR REPLACE INTO project_people '
                '(project_id, person_id, role) VALUES (?, ?, ?)',
                (project_id, person_id, role))

    def save_person(self, person_id: int | None, name: str, role: str = '',
                    notes: str = '',
                    anonymous: bool | None = None,
                    language: str | None = None, *, phone: str = '',
                    email: str = '', social: str = '') -> int:
        """Create (None) or update a person; returns the person's id.
        `anonymous`, `language` None leave them as they were."""
        with self.conn:
            if person_id is None:
                cursor = self.conn.execute(
                    'INSERT INTO people (name, role, phone, email, social, '
                    'notes, uuid, updated_at, anonymous, language) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (name.strip(), role, phone, email, social, notes,
                     uuid4().hex, now_iso(), int(bool(anonymous)),
                     language or ''))
                return cursor.lastrowid
            self.conn.execute(
                'UPDATE people SET name = ?, role = ?, phone = ?, '
                'email = ?, social = ?, '
                'notes = ?, updated_at = ?, anonymous = COALESCE(?, '
                'anonymous), language = COALESCE(?, language) '
                'WHERE id = ?',
                (name.strip(), role, phone, email, social, notes, now_iso(),
                 None if anonymous is None else int(anonymous), language,
                 person_id))
            for row in self.conn.execute(
                    'SELECT project_id FROM project_people '
                    'WHERE person_id = ?', (person_id,)).fetchall():
                self._touch(row['project_id'])
        return person_id

    def add_to_project(self, project_id: int, person_id: int,
                       role: str = '') -> None:
        """Link a person to a project (keeping a role already set)."""
        with self.conn:
            self.conn.execute(
                'INSERT OR IGNORE INTO project_people '
                '(project_id, person_id, role) VALUES (?, ?, ?)',
                (project_id, person_id, role))
            self.conn.execute(
                'UPDATE project_people SET role = ? '
                'WHERE project_id = ? AND person_id = ?',
                (role, project_id, person_id))
            self._touch(project_id, meta=True)

    def remove_from_project(self, project_id: int, person_id: int) -> None:
        """Unlink a person from a project and from its media."""
        with self.conn:
            self.conn.execute(
                'DELETE FROM project_people '
                'WHERE project_id = ? AND person_id = ?',
                (project_id, person_id))
            media = ('SELECT media_id FROM media_people WHERE person_id = ? '
                     'AND media_id IN (SELECT id FROM media '
                     'WHERE project_id = ?)')
            self.conn.execute(
                f'UPDATE media SET updated_at = ? WHERE id IN ({media})',
                (now_iso(), person_id, project_id))
            self.conn.execute(
                f'DELETE FROM media_people WHERE person_id = ? '
                f'AND media_id IN ({media})',
                (person_id, person_id, project_id))
            self._touch(project_id, meta=True)

    def project_people(self, project_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            'SELECT p.id, p.name, p.phone, p.email, p.social, p.notes, '
            'p.anonymous, '
            'p.language, p.uuid, p.avatar, '
            "COALESCE(NULLIF(l.role, ''), p.role) AS role "
            'FROM people p JOIN project_people l ON l.person_id = p.id '
            'WHERE l.project_id = ? ORDER BY p.name',
            (project_id,)).fetchall()

    # -- one person met in several projects ------------------------------

    def duplicate_people(self) -> list[list[sqlite3.Row]]:
        """Groups of people who seem to be one: the same name and the same
        phone number or e-mail address (those said to be different people
        left out). The one with the most projects first."""
        distinct = self.distinct_people()
        by_name: dict[str, list[sqlite3.Row]] = {}
        for row in self.list_people():
            by_name.setdefault(' '.join(fold(row['name']).split()),
                               []).append(row)
        counts = {row['person_id']: row['n'] for row in self.conn.execute(
            'SELECT person_id, count(*) AS n FROM project_people '
            'GROUP BY person_id')}
        groups = []
        for rows in by_name.values():
            if len(rows) < 2:
                continue
            keys = {row['id']: contact_keys(row['phone'], row['email'])
                    for row in rows}
            # People linked by a shared key, step by step.
            left = list(rows)
            while left:
                group = [left.pop(0)]
                grown = True
                while grown:
                    grown = False
                    for row in list(left):
                        if any(keys[row['id']] & keys[g['id']] and
                               frozenset((row['uuid'], g['uuid']))
                               not in distinct for g in group):
                            group.append(row)
                            left.remove(row)
                            grown = True
                if len(group) > 1:
                    group.sort(key=lambda r: (-counts.get(r['id'], 0),
                                              r['id']))
                    groups.append(group)
        return sorted(groups, key=lambda g: fold(g[0]['name']))

    def distinct_people(self) -> set[frozenset]:
        """Pairs of uuids said to be two different people."""
        try:
            pairs = json.loads(self.get_setting('distinct_people', '[]'))
        except ValueError:
            return set()
        return {frozenset(p) for p in pairs if isinstance(p, list)
                and len(p) == 2 and all(isinstance(u, str) for u in p)}

    def set_distinct(self, uuids: Iterable[str]) -> None:
        """These people are not one: never offered as such again."""
        uuids = sorted(set(uuids))
        self.add_distinct(frozenset((a, b)) for i, a in enumerate(uuids)
                          for b in uuids[i + 1:])

    def add_distinct(self, pairs: Iterable[frozenset]) -> bool:
        """Add pairs of people said to be different (from here or from
        another computer); whether any was new."""
        known = self.distinct_people()
        new = {p for p in pairs if len(p) == 2} - known
        if new:
            self.set_setting('distinct_people', json.dumps(
                sorted(sorted(p) for p in known | new)))
        return bool(new)

    def person_projects(self, person_id: int) -> list[str]:
        """The titles of the projects a person is in."""
        return [row['title'] for row in self.conn.execute(
            'SELECT p.title FROM projects p JOIN project_people l '
            'ON l.project_id = p.id WHERE l.person_id = ? '
            'ORDER BY p.start_date DESC, p.title', (person_id,))]

    def merged_into(self, uuid: str) -> str:
        """The uuid of the person a merged one became ('' if none)."""
        seen = {uuid}
        found = ''
        while True:
            row = self.conn.execute(
                "SELECT into_uuid FROM deletions WHERE uuid = ? "
                "AND kind = 'person' AND into_uuid != ''",
                (uuid,)).fetchone()
            if row is None or row['into_uuid'] in seen:
                return found
            found = uuid = row['into_uuid']
            seen.add(uuid)

    def written_digests(self) -> dict[str, str]:
        """Media uuid -> the digest of the metadata last written into
        its file here (see `metadata_writer`)."""
        return {row['uuid']: row['digest'] for row in self.conn.execute(
            'SELECT uuid, digest FROM metadata_written')}

    def written_files(self) -> dict[str, dict[str, int]]:
        """Media uuid -> {file Carnet wrote: its mtime_ns then}."""
        found = {}
        for row in self.conn.execute(
                'SELECT uuid, files FROM metadata_written'):
            try:
                files = json.loads(row['files'])
            except ValueError:
                files = {}
            if isinstance(files, dict):
                found[row['uuid']] = {str(k): v for k, v in files.items()
                                      if isinstance(v, int)}
        return found

    def read_inside(self) -> dict[str, dict[str, object]]:
        """Media uuid -> what its JPEG said inside when last read (only
        those read)."""
        found = {}
        for row in self.conn.execute(
                "SELECT uuid, inside FROM metadata_written "
                "WHERE inside != ''"):
            try:
                values = json.loads(row['inside'])
            except ValueError:
                continue
            if isinstance(values, dict):
                found[row['uuid']] = values
        return found

    def set_written(self, digests: dict[str, str],
                    files: dict[str, dict[str, int]] | None = None,
                    inside: dict[str, dict[str, object]] | None = None
                    ) -> None:
        """Note what was written into the files of these media (and
        when each file was written, if known)."""
        files = files or {}
        inside = inside or {}
        with self.conn:
            self.conn.executemany(
                'INSERT OR REPLACE INTO metadata_written '
                '(uuid, digest, files, inside) VALUES (?, ?, ?, ?)',
                [(uuid, digest, json.dumps(files.get(uuid, {})),
                  json.dumps(inside[uuid]) if uuid in inside else '')
                 for uuid, digest in digests.items()])

    def forget_merge(self, uuid: str) -> None:
        """Forget that a person was merged into another (it comes back
        from the other machines)."""
        with self.conn:
            self.conn.execute(
                "DELETE FROM deletions WHERE uuid = ? AND kind = 'person' "
                "AND into_uuid != ''", (uuid,))

    def merged_people(self) -> dict[str, str]:
        """uuid of every merged person -> the uuid they became."""
        return {row['uuid']: self.merged_into(row['uuid'])
                for row in self.conn.execute(
                    "SELECT uuid FROM deletions WHERE kind = 'person' "
                    "AND into_uuid != ''")}

    def merge_people(self, keep_id: int, other_ids: Iterable[int],
                     when: str | None = None) -> None:
        """Make one person of several: the others' projects, media,
        faces go to `keep_id`, what it lacks is taken from them, and they
        are gone (remembered, so that other machines merge them too)."""
        when = when or now_iso()
        with self.conn:
            keep = self.conn.execute('SELECT * FROM people WHERE id = ?',
                                     (keep_id,)).fetchone()
            if keep is None:
                return
            merged = dict(keep)
            for other_id in other_ids:
                if other_id == keep_id:
                    continue
                other = self.conn.execute(
                    'SELECT * FROM people WHERE id = ?',
                    (other_id,)).fetchone()
                if other is None:
                    continue
                self._merge_person(merged, other, when)
            self.conn.execute(
                'UPDATE people SET role = ?, phone = ?, email = ?, '
                'social = ?, notes = ?, anonymous = ?, language = ?, '
                'avatar = ?, updated_at = ? WHERE id = ?',
                (merged['role'], merged['phone'], merged['email'],
                 merged['social'], merged['notes'], merged['anonymous'],
                 merged['language'], merged['avatar'],
                 max(now_iso(), when), keep_id))

    def _merge_person(self, merged: dict, other, when: str) -> None:
        """Fold one person into `merged` (a row of the one kept); the
        caller commits."""
        keep_id, keep_uuid = merged['id'], merged['uuid']
        for key in ('role', 'phone', 'email', 'social', 'language',
                    'avatar'):
            if not merged[key] and other[key]:
                merged[key] = other[key]
        if other['social'] and other['social'] not in merged['social']:
            merged['social'] = f"{merged['social']}, {other['social']}"
        for line in (other['notes'] or '').splitlines():
            if line.strip() and line not in merged['notes']:
                merged['notes'] = (f"{merged['notes']}\n{line}"
                                   if merged['notes'] else line)
        merged['anonymous'] = max(merged['anonymous'], other['anonymous'])
        # Their projects, with the role they had there.
        for link in self.conn.execute(
                'SELECT project_id, role FROM project_people '
                'WHERE person_id = ?', (other['id'],)).fetchall():
            self.conn.execute(
                'INSERT OR IGNORE INTO project_people '
                '(project_id, person_id, role) VALUES (?, ?, ?)',
                (link['project_id'], keep_id, link['role']))
            if link['role']:
                self.conn.execute(
                    "UPDATE project_people SET role = ? WHERE "
                    "project_id = ? AND person_id = ? AND role = ''",
                    (link['role'], link['project_id'], keep_id))
            self._touch(link['project_id'], meta=True)
        # The media they appear in (changed, so other machines see it).
        media = [row['media_id'] for row in self.conn.execute(
            'SELECT media_id FROM media_people WHERE person_id = ?',
            (other['id'],))]
        for media_id in media:
            self.conn.execute(
                'INSERT OR IGNORE INTO media_people (media_id, person_id) '
                'VALUES (?, ?)', (media_id, keep_id))
        if media:
            self.conn.execute(
                f'UPDATE media SET updated_at = ? WHERE id IN '
                f'({", ".join("?" * len(media))})', (now_iso(), *media))
        # The faces named as them.
        for row in self.conn.execute(
                'SELECT id, faces FROM media_faces WHERE faces LIKE ?',
                (f'%{other["uuid"]}%',)).fetchall():
            try:
                faces = json.loads(row['faces'])
            except ValueError:
                continue
            for face in faces if isinstance(faces, list) else ():
                if not isinstance(face, dict):
                    continue
                if face.get('person') == other['uuid']:
                    face['person'] = keep_uuid
                if isinstance(face.get('not'), list):
                    face['not'] = sorted({keep_uuid if u == other['uuid']
                                          else u for u in face['not']})
            self.conn.execute(
                'UPDATE media_faces SET faces = ?, updated_at = ? '
                'WHERE id = ?', (json.dumps(faces), now_iso(), row['id']))
        self.conn.execute('DELETE FROM people WHERE id = ?', (other['id'],))
        self._bury('person', other['uuid'], '', when, into=keep_uuid)

    def person_links(self, project_id: int) -> list[sqlite3.Row]:
        """Raw project/person links (the role set for this project only)."""
        return self.conn.execute(
            'SELECT l.person_id, p.uuid AS person_uuid, l.role '
            'FROM project_people l JOIN people p ON p.id = l.person_id '
            'WHERE l.project_id = ? ORDER BY l.person_id',
            (project_id,)).fetchall()

    # -- records inside a project -----------------------------------------

    def _save_record(self, table: str, record, touch: bool,
                     stamp: bool | None = None) -> None:
        """Insert (id is None) or update a record of a project.

        `stamp` (by default `touch`) gives the record a new `updated_at`;
        `touch` marks its project as modified. Records coming from a backup
        or another machine keep their times. The caller holds the
        transaction. Table names are internal constants, never user input.
        """
        if not record.uuid:
            record.uuid = uuid4().hex
        if touch if stamp is None else stamp:
            record.updated_at = now_iso()
        elif not record.updated_at:
            record.updated_at = now_iso()
        columns = _columns(type(record))
        values = [getattr(record, name) for name in columns]
        if record.id is None:
            cursor = self.conn.execute(
                f'INSERT INTO {table} ({", ".join(columns)}) '
                f'VALUES ({", ".join("?" * len(columns))})', values)
            record.id = cursor.lastrowid
        else:
            assignments = ', '.join(f'{name} = ?' for name in columns)
            self.conn.execute(
                f'UPDATE {table} SET {assignments} WHERE id = ?',
                values + [record.id])
        if touch:
            self._touch(record.project_id)

    def uuid_in_use(self, table: str, uuid: str) -> bool:
        """Whether a record of `table` already has this uuid."""
        return self.conn.execute(
            f'SELECT 1 FROM {table} WHERE uuid = ?', (uuid,)).fetchone() \
            is not None

    def _delete_record(self, table: str, record_id: int,
                       deleted_at: str | None = None) -> None:
        """Delete a record, and remember it for the other machines."""
        with self.conn:
            row = self.conn.execute(
                f'SELECT r.uuid, r.project_id, p.uuid AS project_uuid '
                f'FROM {table} r JOIN projects p ON p.id = r.project_id '
                f'WHERE r.id = ?', (record_id,)).fetchone()
            if row is not None:
                self._bury(KINDS[table], row['uuid'], row['project_uuid'],
                           deleted_at)
                self.conn.execute(
                    f'DELETE FROM {table} WHERE id = ?', (record_id,))
                self._touch(row['project_id'])

    def record_by_uuid(self, cls: type, table: str, uuid: str):
        """A record of a project from its uuid, or None."""
        row = self.conn.execute(f'SELECT * FROM {table} WHERE uuid = ?',
                                (uuid,)).fetchone()
        if row is None:
            return None
        record = cls(**{name: row[name] for name in ['id', *_columns(cls)]})
        if table == 'files':
            record.tags = [r['name'] for r in self.conn.execute(
                'SELECT name FROM file_tags WHERE file_id = ? '
                'ORDER BY name COLLATE NOCASE', (record.id,))]
        elif table == 'media':
            record.tags = [r['name'] for r in self.conn.execute(
                'SELECT name FROM media_tags WHERE media_id = ? '
                'ORDER BY name COLLATE NOCASE', (record.id,))]
            record.people = [r['person_id'] for r in self.conn.execute(
                'SELECT person_id FROM media_people WHERE media_id = ?',
                (record.id,))]
        elif table == 'agenda':
            record.done = bool(record.done)
        return record

    def _records(self, cls: type, table: str, project_id: int,
                 order: str) -> list:
        rows = self.conn.execute(
            f'SELECT * FROM {table} WHERE project_id = ? ORDER BY {order}',
            (project_id,))
        names = ['id', *_columns(cls)]
        return [cls(**{name: row[name] for name in names}) for row in rows]

    # -- agenda: events and tasks -----------------------------------------

    def save_agenda_item(self, item: AgendaItem,
                         touch: bool = True) -> AgendaItem:
        item.title = item.title.strip()
        item.done = bool(item.done)
        with self.conn:
            self._save_record('agenda', item, touch)
        return item

    def delete_agenda_item(self, item_id: int,
                           deleted_at: str | None = None) -> None:
        self._delete_record('agenda', item_id, deleted_at)

    def agenda(self, project_id: int) -> list[AgendaItem]:
        """Every event and task of a project, in `AgendaItem.sort_key` order.
        """
        items = self._records(AgendaItem, 'agenda', project_id, 'id')
        for item in items:
            item.done = bool(item.done)
        return sorted(items, key=AgendaItem.sort_key)

    # -- budget -----------------------------------------------------------

    def save_transaction(self, transaction: Transaction,
                         touch: bool = True) -> Transaction:
        if transaction.amount < 0:
            raise ValueError('amounts are positive; the kind gives the sign')
        transaction.label = transaction.label.strip()
        transaction.currency = transaction.currency.strip().upper()
        with self.conn:
            self._save_record('transactions', transaction, touch)
        return transaction

    def delete_transaction(self, transaction_id: int,
                           deleted_at: str | None = None) -> None:
        self._delete_record('transactions', transaction_id, deleted_at)

    def transactions(self, project_id: int) -> list[Transaction]:
        """The project's budget lines, most recent day first."""
        return self._records(Transaction, 'transactions', project_id,
                             'day IS NULL, day DESC, id DESC')

    def currencies(self, project_id: int) -> list[str]:
        """Currencies of the project, most recently used first."""
        rows = self.conn.execute(
            'SELECT currency FROM transactions WHERE project_id = ? '
            'GROUP BY currency ORDER BY max(id) DESC', (project_id,))
        return [row['currency'] for row in rows]

    # -- notes ------------------------------------------------------------

    def save_note(self, note: Note, touch: bool = True) -> Note:
        """Save a note; its `updated_at` is refreshed when `touch` is set."""
        if touch or not note.updated_at:
            note.updated_at = now_iso()
        if not note.created_at:
            note.created_at = note.updated_at
        with self.conn:
            self._save_record('notes', note, touch, stamp=False)
        return note

    def delete_note(self, note_id: int,
                    deleted_at: str | None = None) -> None:
        self._delete_record('notes', note_id, deleted_at)

    def notes(self, project_id: int) -> list[Note]:
        """The project's notes by day (undated last), oldest first."""
        return self._records(Note, 'notes', project_id,
                             'day IS NULL, day, created_at, id')

    # -- files and folders ------------------------------------------------

    @property
    def files_dir(self) -> Path | None:
        """Folder holding the stored files (None for in-memory databases)."""
        return None if self.path is None else self.path.parent / 'files'

    def new_stored_name(self, project_uuid: str, filename: str) -> str:
        """A fresh place, relative to `files_dir`, for a file to store.

        Each file gets its own folder, so it keeps a readable name (shown
        by the applications that open it): '<project>/<uuid>/<name>'.
        Only the last part of `filename` is used, never its path.
        """
        if self.files_dir is None:
            raise OSError('this database has no file storage')
        if not _project_folder_ok(project_uuid):
            raise UnsafePath(f'project {project_uuid[:80]!r}')
        folder = f'{project_uuid}/{uuid4().hex}'
        (self.files_dir / folder).mkdir(parents=True, exist_ok=True)
        return f'{folder}/{safe_filename(filename)}'

    def stored_path(self, stored: StoredFile | str) -> Path | None:
        """Where a stored file is on disk; None if the name is unsafe."""
        name = stored.stored_name if isinstance(stored, StoredFile) else stored
        if self.files_dir is None or not name:
            return None
        root = self.files_dir.resolve()
        path = (root / name).resolve()
        return path if path.is_relative_to(root) and path != root else None

    def remove_stored(self, names: Iterable[str]) -> None:
        """Delete stored files by name (see `clear_project_content`)."""
        for name in names:
            path = self.stored_path(name)
            if path is None:
                continue
            try:
                path.unlink(missing_ok=True)
                if path.parent != self.files_dir.resolve():
                    path.parent.rmdir()   # the file's own folder
            except OSError:
                pass

    def _remove_project_files(self, project_uuid: str) -> None:
        folder = self.stored_path(project_uuid) \
            if _project_folder_ok(project_uuid) else None
        if folder is not None and folder.is_dir():
            shutil.rmtree(folder, ignore_errors=True)

    def save_folder(self, folder: Folder, touch: bool = True,
                    stamp: bool | None = None) -> Folder:
        folder.name = folder.name.strip()
        with self.conn:
            self._save_record('folders', folder, touch, stamp)
        return folder

    def folders(self, project_id: int) -> list[Folder]:
        return self._records(Folder, 'folders', project_id,
                             'name COLLATE NOCASE, id')

    def folder_descendants(self, folder_id: int) -> list[int]:
        """The folder's id and those of every folder inside it."""
        rows = self.conn.execute(
            'WITH RECURSIVE tree(id) AS (SELECT ? UNION ALL '
            'SELECT f.id FROM folders f JOIN tree ON f.parent_id = tree.id) '
            'SELECT id FROM tree', (folder_id,))
        return [row['id'] for row in rows]

    def delete_folder(self, folder_id: int,
                      deleted_at: str | None = None) -> None:
        """Delete a folder, its sub-folders and the files they hold."""
        ids = self.folder_descendants(folder_id)
        marks = ', '.join('?' * len(ids))
        files = self.conn.execute(
            f'SELECT f.uuid, f.stored_name, p.uuid AS project_uuid '
            f'FROM files f JOIN projects p ON p.id = f.project_id '
            f'WHERE f.folder_id IN ({marks})', ids).fetchall()
        inner = self.conn.execute(
            f'SELECT f.uuid, p.uuid AS project_uuid FROM folders f '
            f'JOIN projects p ON p.id = f.project_id '
            f'WHERE f.id IN ({marks}) AND f.id != ?',
            [*ids, folder_id]).fetchall()
        with self.conn:
            for row in files:
                self._bury('file', row['uuid'], row['project_uuid'],
                           deleted_at)
            for row in inner:
                self._bury('folder', row['uuid'], row['project_uuid'],
                           deleted_at)
        self._delete_record('folders', folder_id, deleted_at)
        self.remove_stored([row['stored_name'] for row in files])

    def save_file(self, stored: StoredFile, touch: bool = True) -> StoredFile:
        """Save a file's record (name, folder, tags).

        A new name also renames the stored copy, when that is possible.
        """
        stored.name = stored.name.strip()
        if stored.id is not None:
            self._rename_stored(stored)
        if not stored.added_at:
            stored.added_at = now_iso()
        with self.conn:
            self._save_record('files', stored, touch)
            self.conn.execute('DELETE FROM file_tags WHERE file_id = ?',
                              (stored.id,))
            stored.tags = unique_names(stored.tags)
            self.conn.executemany(
                'INSERT INTO file_tags (file_id, name) VALUES (?, ?)',
                [(stored.id, tag) for tag in stored.tags])
        return stored

    def _rename_stored(self, stored: StoredFile) -> None:
        current = self.stored_path(stored)
        if current is None or not current.is_file():
            return
        wanted = safe_filename(stored.name)
        if current.name == wanted:
            return
        target = current.with_name(wanted)
        name = f'{stored.stored_name.rpartition("/")[0]}/{wanted}'
        if target.exists() or self.stored_path(name) != target:
            return
        try:
            current.rename(target)
        except OSError:
            return
        stored.stored_name = name

    def delete_file(self, file_id: int,
                    deleted_at: str | None = None) -> None:
        """Forget a file and delete its stored copy."""
        row = self.conn.execute('SELECT stored_name FROM files WHERE id = ?',
                                (file_id,)).fetchone()
        self._delete_record('files', file_id, deleted_at)
        if row is not None:
            self.remove_stored([row['stored_name']])

    def files(self, project_id: int) -> list[StoredFile]:
        """Every file of the project, in every folder, by name."""
        stored = self._records(StoredFile, 'files', project_id,
                               'name COLLATE NOCASE, id')
        tags: dict[int, list[str]] = {}
        for row in self.conn.execute(
                'SELECT t.file_id, t.name FROM file_tags t '
                'JOIN files f ON f.id = t.file_id WHERE f.project_id = ? '
                'ORDER BY t.name COLLATE NOCASE', (project_id,)):
            tags.setdefault(row['file_id'], []).append(row['name'])
        for item in stored:
            item.tags = tags.get(item.id, [])
        return stored

    def file_tag_names(self, project_id: int) -> list[str]:
        """Tags already given to the project's files, for autocompletion."""
        rows = self.conn.execute(
            'SELECT DISTINCT t.name FROM file_tags t '
            'JOIN files f ON f.id = t.file_id WHERE f.project_id = ? '
            'ORDER BY t.name COLLATE NOCASE', (project_id,))
        return [row['name'] for row in rows]

    def clear_project_content(self, project_id: int,
                              with_media: bool = False) -> list[str]:
        """Remove the agenda, budget, notes and files of a project.

        `with_media` removes its media records too (never their files).

        Used when a backup replaces them. Returns the stored names of the
        files that were removed from the database; the caller deletes them
        once the new content is in place.
        """
        stored = [row['stored_name'] for row in self.conn.execute(
            'SELECT stored_name FROM files WHERE project_id = ?',
            (project_id,))]
        with self.conn:
            self._forget_levels(project_id)
            tables = ['agenda', 'transactions', 'notes', 'files', 'folders',
                      'pins', 'transcripts', 'documents', 'sequences',
                      'fact_checks', 'media_faces', 'walls', 'media_sounds',
                      'media_videos', 'media_rushes', 'stories']
            if with_media:
                tables.append('media')
            for table in tables:
                self.conn.execute(
                    f'DELETE FROM {table} WHERE project_id = ?',
                    (project_id,))
        return stored

    # -- media ------------------------------------------------------------

    def media_root(self, project_uuid: str) -> str:
        """The folder of this machine that holds the project's media."""
        row = self.conn.execute(
            'SELECT path FROM media_roots WHERE project_uuid = ?',
            (project_uuid,)).fetchone()
        return row['path'] if row else ''

    def set_media_root(self, project_uuid: str, path: str) -> None:
        """Choose this machine's media folder for a project.

        This is a setting of the machine: it does not modify the project.
        """
        with self.conn:
            self.conn.execute(
                'INSERT OR REPLACE INTO media_roots (project_uuid, path) '
                'VALUES (?, ?)', (project_uuid, str(path)))

    def own_kind_roots(self, project_uuid: str) -> dict[str, str]:
        """The kinds of media that have a folder of their own on this
        machine (kind -> folder)."""
        return {row['kind']: row['path'] for row in self.conn.execute(
            'SELECT kind, path FROM media_kind_roots WHERE project_uuid = ?',
            (project_uuid,))}

    def set_kind_root(self, project_uuid: str, kind: str,
                      path: str) -> None:
        """Give a kind of media a folder of its own on this machine ('':
        back to the project's media folder). A setting of the machine."""
        with self.conn:
            if path:
                self.conn.execute(
                    'INSERT OR REPLACE INTO media_kind_roots '
                    '(project_uuid, kind, path) VALUES (?, ?, ?)',
                    (project_uuid, kind, str(path)))
            else:
                self.conn.execute(
                    'DELETE FROM media_kind_roots '
                    'WHERE project_uuid = ? AND kind = ?',
                    (project_uuid, kind))

    def kind_roots(self, project_uuid: str) -> dict[str, str]:
        """The folder of each kind of media on this machine: its own, or
        the project's media folder ('' if none)."""
        base = self.media_root(project_uuid)
        roots = {kind: base for kind in MEDIA_KINDS}
        roots.update(self.own_kind_roots(project_uuid))
        return roots

    def set_budget_currency(self, project_id: int, currency: str,
                            rates: dict) -> None:
        """The reference currency of a project's budget, and its rates."""
        with self.conn:
            self.conn.execute(
                'UPDATE projects SET currency = ?, exchange_rates = ? '
                'WHERE id = ?',
                (currency, json.dumps(rates, sort_keys=True), project_id))
            self._touch(project_id, meta=True)

    def set_exchange_rates(self, project_id: int, rates: dict) -> None:
        """The exchange rates of a project's budget."""
        with self.conn:
            self.conn.execute(
                'UPDATE projects SET exchange_rates = ? WHERE id = ?',
                (json.dumps(rates, sort_keys=True), project_id))
            self._touch(project_id, meta=True)

    @property
    def thumbnails_dir(self) -> Path:
        """Thumbnails of the media, kept by this machine."""
        if self.path is None:
            return Path(os.environ.get('XDG_CACHE_HOME')
                        or Path.home() / '.cache') / 'carnet' / 'thumbnails'
        return self.path.parent / 'thumbnails'

    def set_media_templates(self, project_id: int, photo: str, video: str,
                            audio: str) -> None:
        with self.conn:
            self.conn.execute(
                'UPDATE projects SET photo_template = ?, video_template = ?, '
                'audio_template = ? WHERE id = ?',
                (photo, video, audio, project_id))
            self._touch(project_id, meta=True)

    def _save_media_links(self, item: Media) -> None:
        self.conn.execute('DELETE FROM media_tags WHERE media_id = ?',
                          (item.id,))
        item.tags = unique_names(item.tags)
        self.conn.executemany(
            'INSERT INTO media_tags (media_id, name) VALUES (?, ?)',
            [(item.id, tag) for tag in item.tags])
        self.conn.execute('DELETE FROM media_people WHERE media_id = ?',
                          (item.id,))
        item.people = list(dict.fromkeys(item.people))
        self.conn.executemany(
            'INSERT OR IGNORE INTO media_people (media_id, person_id) '
            'VALUES (?, ?)', [(item.id, pid) for pid in item.people])

    def _follow_pairs(self, items: list[Media]) -> list[Media]:
        """A photo taken in RAW+JPEG is one photo: what is changed in one
        of its files, about to be saved, is changed in the other. Returns
        the others to save. A file that joins the other (just imported)
        only fills what either lacks."""
        from .media import pairs
        from .textutils import merge_edit
        given = {item.uuid for item in items}
        others: dict[str, Media] = {}
        for item in items:
            if item.kind != PHOTO or not item.captured_at:
                continue
            near = [item]
            for row in self.conn.execute(
                    'SELECT uuid FROM media WHERE project_id = ? AND '
                    'captured_at = ? AND kind = ? AND uuid != ?',
                    (item.project_id, item.captured_at, PHOTO, item.uuid)
                    ).fetchall():
                near.append(others.get(row['uuid'])
                            or self.media_by_uuid(row['uuid']))
            if len(near) == 1:
                continue
            raw_of = pairs(near)
            raw = raw_of.get(item.uuid, item.uuid)
            before = self.media_by_uuid(item.uuid) if item.uuid else None
            for other in near[1:]:
                if other.uuid in given or \
                        raw_of.get(other.uuid, other.uuid) != raw:
                    continue
                changed = False
                for names in SHARED_BY_PAIR:
                    mine = [getattr(item, name) for name in names]
                    theirs = [getattr(other, name) for name in names]
                    if before is None:
                        if mine[0] in ('', 0, None, []):
                            for name, value in zip(names, theirs):
                                setattr(item, name, list(value) if isinstance(
                                    value, list) else value)
                            continue
                        if theirs[0] not in ('', 0, None, []):
                            continue
                    else:
                        was = [getattr(before, name) for name in names]
                        if mine == was:
                            continue
                        if isinstance(mine[0], list):
                            mine = [merge_edit(theirs[0], was[0], mine[0],
                                               key=lambda x: x)]
                    if mine != theirs:
                        changed = True
                        for name, value in zip(names, mine):
                            setattr(other, name, value)
                if changed:
                    others[other.uuid] = other
        return list(others.values())

    def save_media(self, items: Media | Iterable[Media],
                   touch: bool = True) -> set[str]:
        """Save one or several media (with tags and people) at once.
        Returns the uuids of the other files of a RAW+JPEG photo that
        followed (not when `touch` is false: a synchronisation, a backup
        have them both)."""
        items = [items] if isinstance(items, Media) else list(items)
        followed = self._follow_pairs(items) if touch else []
        items += followed
        with self.conn:
            for item in items:
                if not item.imported_at:
                    item.imported_at = now_iso()
                self._save_record('media', item, touch=False, stamp=touch)
                self._save_media_links(item)
            if touch:
                for project_id in {item.project_id for item in items}:
                    self._touch(project_id)
        return {item.uuid for item in followed}

    def forget_media(self, media_ids: Iterable[int],
                     deleted_at: str | None = None) -> None:
        """Remove media from Carnet. Their files are never touched."""
        ids = list(media_ids)
        if not ids:
            return
        marks = ', '.join('?' * len(ids))
        with self.conn:
            from .media import source_key
            for row in self.conn.execute(
                    f'SELECT m.uuid, m.rel_path, m.original_name, m.size, '
                    f'p.uuid AS project_uuid FROM media m '
                    f'JOIN projects p ON p.id = m.project_id '
                    f'WHERE m.id IN ({marks})', ids).fetchall():
                # Its file is left where it is: the watched folder must
                # not take it back as a file added by hand.
                files = {source_key(name, row['size']) for name in (
                    Path(row['rel_path']).name, row['original_name'])
                    if name}
                self._bury('media', row['uuid'], row['project_uuid'],
                           deleted_at, files)
                for said in self.conn.execute(
                        'SELECT uuid FROM transcripts WHERE media_uuid = ?',
                        (row['uuid'],)).fetchall():
                    self._bury('transcript', said['uuid'],
                               row['project_uuid'], deleted_at)
                self.conn.execute(
                    'DELETE FROM transcripts WHERE media_uuid = ?',
                    (row['uuid'],))
                # Their faces go with them, everywhere: a face of a
                # removed photo must never recognise anyone again.
                self._bury('faces', faces_uuid(row['uuid']),
                           row['project_uuid'], deleted_at)
                self.conn.execute(
                    'DELETE FROM media_faces WHERE media_uuid = ?',
                    (row['uuid'],))
                self._bury('sound', sound_uuid(row['uuid']),
                           row['project_uuid'], deleted_at)
                self._bury('video', video_uuid(row['uuid']),
                           row['project_uuid'], deleted_at)
                self._bury('rush', rush_uuid(row['uuid']),
                           row['project_uuid'], deleted_at)
                for table in ('media_sounds', 'media_levels',
                              'media_videos', 'media_rushes'):
                    self.conn.execute(
                        f'DELETE FROM {table} WHERE media_uuid = ?',
                        (row['uuid'],))
            projects = [row['project_id'] for row in self.conn.execute(
                f'SELECT DISTINCT project_id FROM media WHERE id IN ({marks})',
                ids)]
            self.conn.execute(f'DELETE FROM media WHERE id IN ({marks})', ids)
            for project_id in projects:
                self._touch(project_id)

    def media(self, project_id: int) -> list[Media]:
        """The project's media, in the order they were taken."""
        items = self._records(Media, 'media', project_id,
                              "captured_at = '', captured_at, rel_path")
        by_id = {item.id: item for item in items}
        for row in self.conn.execute(
                'SELECT t.media_id, t.name FROM media_tags t '
                'JOIN media m ON m.id = t.media_id WHERE m.project_id = ? '
                'ORDER BY t.name COLLATE NOCASE', (project_id,)):
            by_id[row['media_id']].tags.append(row['name'])
        for row in self.conn.execute(
                'SELECT l.media_id, l.person_id FROM media_people l '
                'JOIN media m ON m.id = l.media_id WHERE m.project_id = ?',
                (project_id,)):
            by_id[row['media_id']].people.append(row['person_id'])
        return items

    def imported_sources(self) -> dict[str, int]:
        """Source key -> project id of every media already imported."""
        rows = self.conn.execute('SELECT source_key, project_id FROM media')
        return {row['source_key']: row['project_id'] for row in rows}

    def media_tag_names(self, project_id: int) -> list[str]:
        rows = self.conn.execute(
            'SELECT DISTINCT t.name FROM media_tags t '
            'JOIN media m ON m.id = t.media_id WHERE m.project_id = ? '
            'ORDER BY t.name COLLATE NOCASE', (project_id,))
        return [row['name'] for row in rows]

    def media_tags_by_use(self, project_id: int) -> list[str]:
        """The tags of the media, those most given first."""
        return [row['name'] for row in self.conn.execute(
            'SELECT t.name, COUNT(*) AS used FROM media_tags t '
            'JOIN media m ON m.id = t.media_id WHERE m.project_id = ? '
            'GROUP BY t.name ORDER BY used DESC, t.name COLLATE NOCASE',
            (project_id,))]

    def media_place_names(self, project_id: int) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT place FROM media WHERE project_id = ? "
            "AND place != '' ORDER BY place COLLATE NOCASE", (project_id,))
        return [row['place'] for row in rows]

    def person_media_counts(self, project_id: int) -> dict[int, int]:
        """How many media each person is in (a RAW+JPEG photo: one)."""
        from .media import one_each
        counts: dict[int, int] = {}
        for item in one_each(self.media(project_id)):
            for person in item.people:
                counts[person] = counts.get(person, 0) + 1
        return counts

    def media_paths(self, items: Iterable[Media]) -> dict[str, str]:
        """This machine's own paths of media found outside the media folder
        (media uuid -> absolute path)."""
        uuids = [item.uuid for item in items]
        found: dict[str, str] = {}
        for start in range(0, len(uuids), 500):
            chunk = uuids[start:start + 500]
            marks = ', '.join('?' * len(chunk))
            for row in self.conn.execute(
                    f'SELECT media_uuid, path FROM media_paths '
                    f'WHERE media_uuid IN ({marks})', chunk):
                found[row['media_uuid']] = row['path']
        return found

    def moved_folder(self, old: str, new: str) -> None:
        """A folder of this machine moved: the media folders and paths
        that were in it follow."""
        prefix = old.rstrip('/') + '/'
        with self.conn:
            for table in ('media_roots', 'media_kind_roots', 'media_paths'):
                self.conn.execute(
                    f'UPDATE {table} SET path = ? || substr(path, ?) '
                    f'WHERE path = ? OR substr(path, 1, ?) = ?',
                    (new.rstrip('/'), len(old.rstrip('/')) + 1,
                     old.rstrip('/'), len(prefix), prefix))

    def moved_settings(self, old: str, new: str) -> None:
        """The folders of this machine's settings that were in `old`
        follow it to `new`."""
        old, new = old.rstrip('/'), new.rstrip('/')
        with self.conn:
            for row in self.conn.execute(
                    'SELECT key, value FROM local_settings').fetchall():
                key, value = row['key'], row['value'] or ''
                if key == 'backup_disks':
                    self._move_backup_disks(value, old, new)
                elif (key in ('default_media_base', 'developed_folder',
                            'mirror_at') or key.startswith((
                                'default_folder_', 'developed_folder:',
                                'cloud_local:'))) and \
                        (value == old or value.startswith(old + '/')):
                    self.conn.execute(
                        'UPDATE local_settings SET value = ? WHERE key = ?',
                        (new + value[len(old):], key))

    def _move_backup_disks(self, value: str, old: str, new: str) -> None:
        """The backup disks (see `copies`) that were in `old`."""
        try:
            declared = json.loads(value)
            for disk in declared:
                path = disk['path']
                if path == old or path.startswith(old + '/'):
                    disk['path'] = new + path[len(old):]
        except (ValueError, KeyError, TypeError, AttributeError):
            return
        self.conn.execute(
            "UPDATE local_settings SET value = ? WHERE key = 'backup_disks'",
            (json.dumps(declared),))

    def forget_media_path(self, media_uuid: str, path: str) -> None:
        """Forget where a media was on this machine, if it was `path`."""
        with self.conn:
            self.conn.execute(
                'DELETE FROM media_paths WHERE media_uuid = ? AND path = ?',
                (media_uuid, path))

    def set_media_paths(self, paths: dict[str, str]) -> None:
        """Remember where media are on this machine (see `media_paths`)."""
        with self.conn:
            self.conn.executemany(
                'INSERT OR REPLACE INTO media_paths (media_uuid, path) '
                'VALUES (?, ?)', list(paths.items()))

    def locate(self, item: Media, root: str | dict[str, str],
               paths: dict[str, str] | None = None) -> Path | None:
        """Where a media file should be on this machine (None: unknown).

        `root` is the media folder, or the folder of each kind (see
        `kind_roots`).
        """
        if paths and item.uuid in paths:
            return Path(paths[item.uuid])
        if isinstance(root, dict):
            root = root.get(item.kind, '')
        if not root:
            return None
        return Path(root) / item.rel_path

    # -- map pins -----------------------------------------------------------

    def save_pin(self, pin: Pin, touch: bool = True) -> Pin:
        pin.title = pin.title.strip()
        with self.conn:
            self._save_record('pins', pin, touch)
        return pin

    def delete_pin(self, pin_id: int, deleted_at: str | None = None) -> None:
        self._delete_record('pins', pin_id, deleted_at)

    def pins(self, project_id: int) -> list[Pin]:
        return self._records(Pin, 'pins', project_id, 'title, id')

    # -- facts checked -------------------------------------------------------

    def save_fact_check(self, check: FactCheck,
                        touch: bool = True) -> FactCheck:
        with self.conn:
            self._save_record('fact_checks', check, touch)
        return check

    def delete_fact_check(self, check_id: int,
                          deleted_at: str | None = None) -> None:
        self._delete_record('fact_checks', check_id, deleted_at)

    def fact_checks(self, project_id: int) -> list[FactCheck]:
        return self._records(FactCheck, 'fact_checks', project_id, 'id')

    # -- integrity of the media files --------------------------------------

    def media_checks(self) -> dict[str, sqlite3.Row]:
        return {row['media_uuid']: row for row in self.conn.execute(
            'SELECT * FROM media_checks')}

    def set_media_checks(self, checks: list[tuple]) -> None:
        """(uuid, size, mtime_ns, checked_at, state) of files read."""
        with self.conn:
            self.conn.executemany(
                'INSERT OR REPLACE INTO media_checks (media_uuid, size, '
                'mtime_ns, checked_at, state) VALUES (?, ?, ?, ?, ?)',
                checks)

    def places_named(self) -> set[str]:
        return {row[0] for row in self.conn.execute(
            'SELECT media_uuid FROM media_places_named')}

    def mark_places_named(self, uuids: list[str]) -> None:
        with self.conn:
            self.conn.executemany(
                'INSERT OR IGNORE INTO media_places_named VALUES (?)',
                [(u,) for u in uuids])

    def forget_place_named(self, uuids: list[str]) -> None:
        """A new position (a track): its town may be named again."""
        with self.conn:
            self.conn.executemany(
                'DELETE FROM media_places_named WHERE media_uuid = ?',
                [(u,) for u in uuids])

    # -- paper edits -------------------------------------------------------

    def save_sequence(self, sequence: Sequence,
                      touch: bool = True) -> Sequence:
        sequence.title = sequence.title.strip()
        with self.conn:
            self._save_record('sequences', sequence, touch)
        return sequence

    def delete_sequence(self, sequence_id: int,
                        deleted_at: str | None = None) -> None:
        self._delete_record('sequences', sequence_id, deleted_at)

    def sequences(self, project_id: int) -> list[Sequence]:
        return self._records(Sequence, 'sequences', project_id,
                             'title, id')

    # -- walls -------------------------------------------------------------

    def save_wall(self, wall: Wall, touch: bool = True) -> Wall:
        wall.title = wall.title.strip()
        with self.conn:
            self._save_record('walls', wall, touch)
        return wall

    def delete_wall(self, wall_id: int,
                    deleted_at: str | None = None) -> None:
        self._delete_record('walls', wall_id, deleted_at)

    def walls(self, project_id: int) -> list[Wall]:
        return self._records(Wall, 'walls', project_id, 'title, id')

    # -- travel documents -------------------------------------------------

    def save_document(self, document: Document,
                      touch: bool = True) -> Document:
        document.title = document.title.strip()
        with self.conn:
            self._save_record('documents', document, touch)
        return document

    def delete_document(self, document_id: int,
                        deleted_at: str | None = None) -> None:
        self._delete_record('documents', document_id, deleted_at)

    def documents(self, project_id: int) -> list[Document]:
        return self._records(Document, 'documents', project_id,
                             "expires = '', expires, title, id")

    def personal_documents(self) -> list[PersonalDocument]:
        names = ['id', *_columns(PersonalDocument)]
        return [PersonalDocument(**{n: row[n] for n in names})
                for row in self.conn.execute(
                    'SELECT * FROM personal_documents '
                    "ORDER BY expires = '', expires, title, id")]

    def save_personal_document(self, document: PersonalDocument,
                               stamp: bool = True) -> PersonalDocument:
        """Insert or update (by uuid when it comes from elsewhere)."""
        document.title = document.title.strip()
        if not document.uuid:
            document.uuid = uuid4().hex
        if stamp or not document.updated_at:
            document.updated_at = now_iso()
        columns = _columns(PersonalDocument)
        values = [getattr(document, name) for name in columns]
        with self.conn:
            if document.id is None:
                row = self.conn.execute(
                    'SELECT id FROM personal_documents WHERE uuid = ?',
                    (document.uuid,)).fetchone()
                document.id = row['id'] if row else None
            if document.id is None:
                document.id = self.conn.execute(
                    f'INSERT INTO personal_documents ({", ".join(columns)}) '
                    f'VALUES ({", ".join("?" * len(columns))})',
                    values).lastrowid
            else:
                self.conn.execute(
                    'UPDATE personal_documents SET '
                    + ', '.join(f'{n} = ?' for n in columns)
                    + ' WHERE id = ?', values + [document.id])
        return document

    def delete_personal_document(self, document_id: int,
                                 deleted_at: str | None = None) -> None:
        with self.conn:
            row = self.conn.execute(
                'SELECT uuid FROM personal_documents WHERE id = ?',
                (document_id,)).fetchone()
            if row is not None:
                self._bury('personal_document', row['uuid'], '',
                           deleted_at)
                self.conn.execute(
                    'DELETE FROM personal_documents WHERE id = ?',
                    (document_id,))
        if row is not None:
            folder = self._personal_folder(row['uuid'])
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)

    def _personal_folder(self, uuid: str) -> Path | None:
        """The folder of the scan of one's own document; None if there
        is no file storage or `uuid` could not name a folder (never one
        outside `files/personal`)."""
        if self.files_dir is None or not valid_id(uuid):
            return None
        return self.files_dir / 'personal' / uuid

    def personal_scan(self, document: PersonalDocument) -> Path | None:
        """Where the scan of one's own document is (None if none)."""
        folder = self._personal_folder(document.uuid)
        if not document.scan or folder is None:
            return None
        path = folder / safe_filename(document.scan)
        return path if path.is_file() else None

    def set_personal_scan(self, document: PersonalDocument,
                          source: Path | None) -> None:
        """Keep a copy of `source` as the document's scan (None: no
        scan any more); the caller saves the document."""
        if self.files_dir is None:
            return
        if not document.uuid:
            document.uuid = uuid4().hex
        folder = self._personal_folder(document.uuid)
        if folder is None:
            raise UnsafePath(f'document {document.uuid[:80]!r}')
        if source is None:
            shutil.rmtree(folder, ignore_errors=True)
            document.scan = ''
            return
        name = safe_filename(Path(source).name)
        folder.mkdir(parents=True, exist_ok=True)
        # The new one copied first: the scan there is never lost when the
        # copy fails, nor when it is the one chosen again.
        partial = folder / f'.{name}.{uuid4().hex[:8]}.part'
        try:
            shutil.copyfile(source, partial)
        except OSError:
            partial.unlink(missing_ok=True)
            raise
        for old in folder.iterdir():
            if old != partial and old.is_file():
                old.unlink(missing_ok=True)
        os.replace(partial, folder / name)
        document.scan = name

    # -- faces ------------------------------------------------------------

    def save_faces(self, record: MediaFaces, touch: bool = True,
                   stamp: bool | None = None) -> MediaFaces:
        """`touch`: the reporter said who someone is (the project
        changed); a photo merely looked at gets a new time only."""
        record.uuid = record.uuid or faces_uuid(record.media_uuid)
        if record.id is None:
            found = self.record_by_uuid(MediaFaces, 'media_faces',
                                        record.uuid)
            if found is not None:
                record.id = found.id
        with self.conn:
            self._save_record('media_faces', record, touch, stamp)
        return record

    def delete_faces(self, record_id: int,
                     deleted_at: str | None = None) -> None:
        self._delete_record('media_faces', record_id, deleted_at)

    def faces_of(self, media_uuid: str) -> MediaFaces | None:
        return self.record_by_uuid(MediaFaces, 'media_faces',
                                   faces_uuid(media_uuid))

    def all_faces(self, project_id: int | None = None
                  ) -> list[MediaFaces]:
        """The faces of a project's photos (every project: None, to
        recognise someone met before)."""
        if project_id is not None:
            return self._records(MediaFaces, 'media_faces', project_id,
                                 'id')
        return [MediaFaces(**dict(row)) for row in self.conn.execute(
            'SELECT * FROM media_faces ORDER BY id')]

    # -- what is wrong with the sound -------------------------------------

    def save_sound(self, record: MediaSound, touch: bool = True,
                   stamp: bool | None = None) -> MediaSound:
        """`touch`: the reporter decided something (the project changed);
        a sound merely listened to gets a new time only."""
        record.uuid = record.uuid or sound_uuid(record.media_uuid)
        if record.id is None:
            found = self.record_by_uuid(MediaSound, 'media_sounds',
                                        record.uuid)
            if found is not None:
                record.id = found.id
        with self.conn:
            self._save_record('media_sounds', record, touch, stamp)
        return record

    def delete_sound(self, record_id: int,
                     deleted_at: str | None = None) -> None:
        self._delete_record('media_sounds', record_id, deleted_at)

    def sound_of(self, media_uuid: str) -> MediaSound | None:
        return self.record_by_uuid(MediaSound, 'media_sounds',
                                   sound_uuid(media_uuid))

    def sounds(self, project_id: int) -> list[MediaSound]:
        """What was heard in the media of a project."""
        return self._records(MediaSound, 'media_sounds', project_id, 'id')

    def levels(self, media_uuid: str) -> bytes:
        """The levels of a sound, as this computer heard it (b'': it did
        not)."""
        row = self.conn.execute(
            'SELECT levels FROM media_levels WHERE media_uuid = ?',
            (media_uuid,)).fetchone()
        return bytes(row['levels']) if row is not None else b''

    def set_levels(self, media_uuid: str, levels: bytes) -> None:
        with self.conn:
            self.conn.execute(
                'INSERT OR REPLACE INTO media_levels (media_uuid, levels) '
                'VALUES (?, ?)', (media_uuid, levels))

    def _forget_levels(self, project_id: int) -> None:
        """Nothing is left here of the sounds of a project removed."""
        self.conn.execute(
            'DELETE FROM media_levels WHERE media_uuid IN '
            '(SELECT media_uuid FROM media_sounds WHERE project_id = ?)',
            (project_id,))

    # -- damaged videos ---------------------------------------------------

    def save_video(self, record: MediaVideo,
                   touch: bool = True) -> MediaVideo:
        record.uuid = record.uuid or video_uuid(record.media_uuid)
        if record.id is None:
            found = self.record_by_uuid(MediaVideo, 'media_videos',
                                        record.uuid)
            if found is not None:
                record.id = found.id
        with self.conn:
            self._save_record('media_videos', record, touch)
        return record

    def delete_video(self, record_id: int,
                     deleted_at: str | None = None) -> None:
        self._delete_record('media_videos', record_id, deleted_at)

    def videos(self, project_id: int) -> list[MediaVideo]:
        """What was decided about the videos of a project."""
        return self._records(MediaVideo, 'media_videos', project_id, 'id')

    # -- what is chosen in the rushes -------------------------------------

    def save_rush(self, record: MediaRush, touch: bool = True) -> MediaRush:
        record.uuid = record.uuid or rush_uuid(record.media_uuid)
        if record.id is None:
            found = self.record_by_uuid(MediaRush, 'media_rushes',
                                        record.uuid)
            if found is not None:
                record.id = found.id
        with self.conn:
            self._save_record('media_rushes', record, touch)
        return record

    def delete_rush(self, record_id: int,
                    deleted_at: str | None = None) -> None:
        self._delete_record('media_rushes', record_id, deleted_at)

    def rushes(self, project_id: int) -> list[MediaRush]:
        """What was chosen in the media of a project."""
        return self._records(MediaRush, 'media_rushes', project_id, 'id')

    # -- the stories of Derush --------------------------------------------

    def save_story(self, story: Story, touch: bool = True) -> Story:
        story.title = story.title.strip()
        with self.conn:
            self._save_record('stories', story, touch)
        return story

    def delete_story(self, story_id: int,
                     deleted_at: str | None = None) -> None:
        self._delete_record('stories', story_id, deleted_at)

    def stories(self, project_id: int) -> list[Story]:
        return self._records(Story, 'stories', project_id, 'title, id')

    # -- transcripts ------------------------------------------------------

    def save_transcript(self, transcript: Transcript,
                        touch: bool = True) -> Transcript:
        transcript.uuid = transcript.uuid or transcript_uuid(
            transcript.media_uuid)
        with self.conn:
            self._save_record('transcripts', transcript, touch)
        return transcript

    def delete_transcript(self, transcript_id: int,
                          deleted_at: str | None = None) -> None:
        self._delete_record('transcripts', transcript_id, deleted_at)

    def transcript(self, media_uuid: str) -> Transcript | None:
        """The transcript of a media, if it has one."""
        return self.record_by_uuid(Transcript, 'transcripts',
                                   transcript_uuid(media_uuid))

    def transcripts(self, project_id: int) -> list[Transcript]:
        return self._records(Transcript, 'transcripts', project_id, 'id')

    def transcribed(self, project_id: int) -> set[str]:
        """The uuids of the media of a project that have a transcript."""
        return {row['media_uuid'] for row in self.conn.execute(
            'SELECT media_uuid FROM transcripts WHERE project_id = ?',
            (project_id,))}
