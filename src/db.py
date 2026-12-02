# db.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""SQLite storage for Carnet: projects, places, tags and people."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

from .textutils import unique_names

DEFAULT_NAMING_TEMPLATE = (
    '{date:%Y-%m-%d}/{category}/{camera}_{counter:04d}{ext}')

PersonLinks = Iterable[tuple[int, str]]   # (person id, role)

IN_PROGRESS = 'in-progress'
UPCOMING = 'upcoming'
FINISHED = 'finished'
UNDATED = 'undated'
STATUSES = (IN_PROGRESS, UPCOMING, FINISHED, UNDATED)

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
]


def default_db_path() -> Path:
    """Where the database lives (`CARNET_DB` overrides it)."""
    override = os.environ.get('CARNET_DB')
    if override:
        return Path(override)
    data_home = os.environ.get('XDG_DATA_HOME')
    base = Path(data_home) if data_home else Path.home() / '.local' / 'share'
    return base / 'carnet' / 'carnet.db'


def now_iso() -> str:
    """Current UTC time (millisecond precision), as stored in `updated_at`.

    The fixed width makes plain string comparison order times correctly.
    """
    now = datetime.now(timezone.utc)
    return now.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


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
    updated_at: str = ''
    places: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)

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

    def close(self) -> None:
        self.conn.close()

    def _migrate(self) -> None:
        version = self.conn.execute('PRAGMA user_version').fetchone()[0]
        for index in range(version, len(MIGRATIONS)):
            self.conn.executescript(
                f'BEGIN;{MIGRATIONS[index]}'
                f'PRAGMA user_version = {index + 1};COMMIT;')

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
            updated_at=row['updated_at'], places=places, tags=tags)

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
        values = (project.title.strip(), project.start_date, project.end_date,
                  project.summary, project.root_dir, project.naming_template,
                  project.cover_path, project.uuid, project.updated_at)
        with self.conn:
            if project.id is None:
                cursor = self.conn.execute(
                    'INSERT INTO projects (title, start_date, end_date, '
                    'summary, root_dir, naming_template, cover_path, uuid, '
                    'updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)', values)
                project.id = cursor.lastrowid
            else:
                self.conn.execute(
                    'UPDATE projects SET title = ?, start_date = ?, '
                    'end_date = ?, summary = ?, root_dir = ?, '
                    'naming_template = ?, cover_path = ?, uuid = ?, '
                    'updated_at = ? WHERE id = ?', values + (project.id,))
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

    def set_summary(self, project_id: int, summary: str) -> None:
        with self.conn:
            self.conn.execute(
                'UPDATE projects SET summary = ?, updated_at = ? '
                'WHERE id = ?', (summary, now_iso(), project_id))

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

    def delete_project(self, project_id: int) -> None:
        with self.conn:
            self.conn.execute(
                'DELETE FROM projects WHERE id = ?', (project_id,))

    # -- tags and places --------------------------------------------------

    def tag_names(self) -> list[str]:
        """Every tag already used, for autocompletion."""
        rows = self.conn.execute('SELECT name FROM tags ORDER BY name')
        return [row['name'] for row in rows]

    def place_names(self) -> list[str]:
        """Every place already used, for autocompletion."""
        rows = self.conn.execute('SELECT name FROM places ORDER BY name')
        return [row['name'] for row in rows]

    def list_places(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            'SELECT p.name, p.kind, parent.name AS parent, '
            'p.latitude, p.longitude FROM places p '
            'LEFT JOIN places parent ON parent.id = p.parent_id '
            'ORDER BY p.name').fetchall()

    # -- people (collaborators) -------------------------------------------

    def add_person(self, name: str, role: str = '', contact: str = '',
                   notes: str = '') -> int:
        with self.conn:
            cursor = self.conn.execute(
                'INSERT INTO people (name, role, contact, notes, uuid) '
                'VALUES (?, ?, ?, ?, ?)',
                (name.strip(), role, contact, notes, uuid4().hex))
        return cursor.lastrowid

    def upsert_person(self, uuid: str, name: str, role: str = '',
                      contact: str = '', notes: str = '') -> int:
        """Create or update the person identified by `uuid`."""
        with self.conn:
            row = self.conn.execute(
                'SELECT id FROM people WHERE uuid = ?', (uuid,)).fetchone()
            if row:
                self.conn.execute(
                    'UPDATE people SET name = ?, role = ?, contact = ?, '
                    'notes = ? WHERE id = ?',
                    (name.strip(), role, contact, notes, row['id']))
                return row['id']
            cursor = self.conn.execute(
                'INSERT INTO people (name, role, contact, notes, uuid) '
                'VALUES (?, ?, ?, ?, ?)',
                (name.strip(), role, contact, notes, uuid))
        return cursor.lastrowid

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

    def project_people(self, project_id: int) -> list[sqlite3.Row]:
        return self.conn.execute(
            'SELECT p.id, p.name, p.contact, p.notes, '
            "COALESCE(NULLIF(l.role, ''), p.role) AS role "
            'FROM people p JOIN project_people l ON l.person_id = p.id '
            'WHERE l.project_id = ? ORDER BY p.name',
            (project_id,)).fetchall()

    def person_links(self, project_id: int) -> list[sqlite3.Row]:
        """Raw project/person links (the role set for this project only)."""
        return self.conn.execute(
            'SELECT l.person_id, p.uuid AS person_uuid, l.role '
            'FROM project_people l JOIN people p ON p.id = l.person_id '
            'WHERE l.project_id = ? ORDER BY l.person_id',
            (project_id,)).fetchall()
