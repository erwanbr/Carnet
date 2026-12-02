# backup.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Export and import of Carnet data as a self-describing zip archive.

The archive holds `carnet.json`, the cover images under `covers/` and the
files stored in projects under `files/`. Every project and person carries
a stable `uuid`, so importing the same archive again, or one made on
another machine, updates projects instead of duplicating them: the most
recently modified version wins, with everything inside it (agenda, budget,
notes, folders and files).
"""

from __future__ import annotations

import json
import shutil
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from .db import (DEFAULT_NAMING_TEMPLATE, EVENT, EXPENSE, INCOME, TASK,
                 AgendaItem, Database, Folder, Note, Project, StoredFile,
                 Transaction)
from .richtext import MARKDOWN, PLAIN

FORMAT = 'carnet-backup'
VERSION = 3
DATA_FILE = 'carnet.json'
COVERS_DIR = 'covers'
FILES_DIR = 'files'
CONTENT_KEYS = ('agenda', 'transactions', 'notes', 'folders', 'files')
COVER_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp')
MAX_COVER_BYTES = 20 * 1024 * 1024


class BackupError(Exception):
    """The archive is unreadable or is not a Carnet backup."""


@dataclass
class ImportResult:
    """What an import did, project by project."""

    created: int = 0
    updated: int = 0
    skipped: int = 0


def build_backup(db: Database, project_ids: Iterable[int] | None = None,
                 ) -> tuple[dict, list[tuple[Path, str]]]:
    """Return the data to export and the (file, archive name) pairs.

    All projects are exported unless `project_ids` restricts them.
    """
    projects = db.list_projects()
    if project_ids is not None:
        wanted = set(project_ids)
        projects = [p for p in projects if p.id in wanted]

    people_by_id = {row['id']: row for row in db.list_people()}
    files: list[tuple[Path, str]] = []
    exported = []
    used_people: set[int] = set()
    used_places: set[str] = set()
    for project in projects:
        links = db.person_links(project.id)
        used_people.update(link['person_id'] for link in links)
        used_places.update(name.casefold() for name in project.places)

        cover = ''
        if project.cover_path and Path(project.cover_path).is_file():
            source = Path(project.cover_path)
            cover = f'{COVERS_DIR}/{source.name}'
            files.append((source, cover))

        content, stored = _project_content(db, project)
        files.extend(stored)
        exported.append({
            'uuid': project.uuid,
            'title': project.title,
            'start_date': project.start_date,
            'end_date': project.end_date,
            'summary': project.summary,
            'root_dir': project.root_dir,
            'naming_template': project.naming_template,
            'cover': cover,
            'updated_at': project.updated_at,
            'places': project.places,
            'tags': project.tags,
            'people': [{'person_uuid': link['person_uuid'],
                        'role': link['role']} for link in links],
            **content,
        })

    everything = project_ids is None
    data = {
        'format': FORMAT,
        'version': VERSION,
        'exported_at': datetime.now(timezone.utc).isoformat(
            timespec='seconds'),
        'projects': exported,
        'places': [dict(row) for row in db.list_places()
                   if everything or row['name'].casefold() in used_places],
        'people': [{'uuid': row['uuid'], 'name': row['name'],
                    'role': row['role'], 'contact': row['contact'],
                    'notes': row['notes']}
                   for row in people_by_id.values()
                   if everything or row['id'] in used_people],
        'media': [],  # filled in once Carnet tracks media files
    }
    return data, files


def _project_content(db: Database, project: Project,
                     ) -> tuple[dict, list[tuple[Path, str]]]:
    """The agenda, budget, notes, folders and files of a project."""
    folder_uuids = {f.id: f.uuid for f in db.folders(project.id)}
    content = {
        'agenda': [{
            'uuid': item.uuid, 'kind': item.kind, 'title': item.title,
            'day': item.day, 'start_time': item.start_time,
            'end_time': item.end_time, 'location': item.location,
            'details': item.details, 'done': item.done,
        } for item in db.agenda(project.id)],
        'transactions': [{
            'uuid': line.uuid, 'kind': line.kind, 'day': line.day,
            'category': line.category, 'label': line.label,
            'amount': line.amount, 'currency': line.currency,
            'notes': line.notes,
        } for line in db.transactions(project.id)],
        'notes': [{
            'uuid': note.uuid, 'day': note.day, 'title': note.title,
            'body': note.body, 'body_format': note.body_format,
            'created_at': note.created_at, 'updated_at': note.updated_at,
        } for note in db.notes(project.id)],
        'folders': [{
            'uuid': folder.uuid, 'name': folder.name,
            'parent': folder_uuids.get(folder.parent_id),
        } for folder in db.folders(project.id)],
        'files': [],
    }
    stored = []
    for item in db.files(project.id):
        path = db.stored_path(item)
        if path is None or not path.is_file():
            continue
        name = f'{FILES_DIR}/{item.uuid}/{path.name}'
        stored.append((path, name))
        content['files'].append({
            'uuid': item.uuid, 'name': item.name,
            'original_name': item.original_name, 'mime': item.mime,
            'size': item.size, 'added_at': item.added_at,
            'folder': folder_uuids.get(item.folder_id),
            'tags': item.tags, 'archive_name': name,
        })
    return content, stored


def export_backup(db: Database, dest: str | Path,
                  project_ids: Iterable[int] | None = None) -> int:
    """Write the backup archive to `dest` and return the project count.

    The file is written in place, without a temporary sibling: a path
    obtained through a sandbox file portal only grants that one file.
    """
    data, files = build_backup(db, project_ids)
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    with zipfile.ZipFile(dest, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(DATA_FILE, payload)
        for source, name in files:
            archive.write(source, name)
    return len(data['projects'])


def _clean_date(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _text(value: object) -> str:
    return value if isinstance(value, str) else ''


def _time(value: object) -> str | None:
    """A 'HH:MM' time, or None."""
    if (isinstance(value, str) and len(value) == 5 and value[2] == ':'
            and value[:2].isdigit() and value[3:].isdigit()
            and int(value[:2]) < 24 and int(value[3:]) < 60):
        return value
    return None


def _entries(entry: dict, key: str) -> list[dict]:
    value = entry.get(key)
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _names(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _read_data(archive: zipfile.ZipFile) -> dict:
    try:
        data = json.loads(archive.read(DATA_FILE))
    except (KeyError, ValueError) as error:
        raise BackupError('not a Carnet backup (no readable '
                          f'{DATA_FILE})') from error
    if not isinstance(data, dict) or data.get('format') != FORMAT:
        raise BackupError('not a Carnet backup')
    version = data.get('version')
    if not isinstance(version, int) or not 1 <= version <= VERSION:
        raise BackupError(f'unsupported backup version: {version!r}')
    return data


def _extract_cover(db: Database, archive: zipfile.ZipFile,
                   name: str) -> str:
    """Copy a cover out of the archive; returns its new path or ''."""
    if not name or db.covers_dir is None:
        return ''
    try:
        info = archive.getinfo(name)
    except KeyError:
        return ''
    if info.file_size > MAX_COVER_BYTES:
        return ''
    extension = Path(name).suffix.lower()
    if extension not in COVER_EXTENSIONS:
        extension = '.jpg'
    # Only the extension of the archived name is used: never its path.
    target = db.new_cover_path(extension)
    target.write_bytes(archive.read(info))
    return str(target)


def import_backup(db: Database, source: str | Path, *,
                  overwrite: bool = False) -> ImportResult:
    """Merge a backup archive into the database.

    Projects are matched by `uuid`. An existing project is only replaced
    when the archive's version is newer, unless `overwrite` is set.
    """
    result = ImportResult()
    try:
        archive_file = zipfile.ZipFile(source)
    except (zipfile.BadZipFile, OSError) as error:
        raise BackupError(f'cannot read {source}: {error}') from error

    with archive_file as archive:
        data = _read_data(archive)

        people: dict[str, int] = {}
        for entry in data.get('people', []):
            if not isinstance(entry, dict) or not entry.get('uuid'):
                continue
            people[entry['uuid']] = db.upsert_person(
                entry['uuid'], _text(entry.get('name')),
                _text(entry.get('role')), _text(entry.get('contact')),
                _text(entry.get('notes')))

        for entry in data.get('projects', []):
            if not isinstance(entry, dict) or not _text(entry.get('title')):
                raise BackupError('a project in the backup has no title')
            _import_project(db, archive, entry, people, result, overwrite)
    return result


def _import_project(db: Database, archive: zipfile.ZipFile, entry: dict,
                    people: dict[str, int], result: ImportResult,
                    overwrite: bool) -> None:
    uuid = _text(entry.get('uuid'))
    updated_at = _text(entry.get('updated_at'))
    existing = db.find_project_by_uuid(uuid) if uuid else None
    if (existing and not overwrite
            and updated_at <= existing.updated_at):
        result.skipped += 1
        return

    project = Project(
        id=existing.id if existing else None,
        title=_text(entry.get('title')).strip(),
        start_date=_clean_date(entry.get('start_date')),
        end_date=_clean_date(entry.get('end_date')),
        summary=_text(entry.get('summary')),
        root_dir=_text(entry.get('root_dir')),
        naming_template=(_text(entry.get('naming_template'))
                         or DEFAULT_NAMING_TEMPLATE),
        cover_path=_extract_cover(db, archive, _text(entry.get('cover'))),
        uuid=uuid,
        updated_at=updated_at,
        places=_names(entry.get('places')),
        tags=_names(entry.get('tags')))

    links = []
    for link in entry.get('people', []):
        if isinstance(link, dict) and link.get('person_uuid') in people:
            links.append((people[link['person_uuid']],
                          _text(link.get('role'))))

    db.save_project(project, touch=False, person_links=links)
    if any(key in entry for key in CONTENT_KEYS):
        # Older backups have no content: what is here is then kept.
        removed = db.clear_project_content(project.id)
        _import_content(db, archive, project, entry)
        db.remove_stored(removed)
    if existing:
        if existing.cover_path != project.cover_path:
            db.remove_cover(existing.cover_path)
        result.updated += 1
    else:
        result.created += 1


def _import_content(db: Database, archive: zipfile.ZipFile,
                    project: Project, entry: dict) -> None:
    """Restore what a backup holds inside a project (already emptied)."""
    pid = project.id
    seen: set[str] = set()

    def uuid(item: dict, table: str) -> str:
        """The record's uuid, or '' (a new one) if missing or taken."""
        value = _text(item.get('uuid'))
        if not value or value in seen or db.uuid_in_use(table, value):
            return ''
        seen.add(value)
        return value

    for item in _entries(entry, 'agenda'):
        if not _text(item.get('title')).strip():
            continue
        db.save_agenda_item(AgendaItem(
            None, pid, TASK if item.get('kind') == TASK else EVENT,
            _text(item['title']), _clean_date(item.get('day')),
            _time(item.get('start_time')), _time(item.get('end_time')),
            _text(item.get('location')), _text(item.get('details')),
            item.get('done') is True, uuid(item, 'agenda')),
            touch=False)

    for item in _entries(entry, 'transactions'):
        amount = item.get('amount')
        currency = _text(item.get('currency')).upper()
        if (not isinstance(amount, int) or isinstance(amount, bool)
                or amount < 0 or len(currency) != 3):
            continue
        db.save_transaction(Transaction(
            None, pid, INCOME if item.get('kind') == INCOME else EXPENSE,
            _clean_date(item.get('day')),
            _text(item.get('category')) or 'other',
            _text(item.get('label')), amount, currency,
            _text(item.get('notes')), uuid(item, 'transactions')),
            touch=False)

    for item in _entries(entry, 'notes'):
        db.save_note(Note(
            None, pid, _clean_date(item.get('day')),
            _text(item.get('title')), _text(item.get('body')),
            _text(item.get('created_at')), _text(item.get('updated_at')),
            uuid(item, 'notes'),
            MARKDOWN if item.get('body_format') == MARKDOWN else PLAIN),
            touch=False)

    folders = _import_folders(db, pid, _entries(entry, 'folders'))

    for item in _entries(entry, 'files'):
        name = _text(item.get('name')).strip()
        source = _text(item.get('archive_name'))
        try:
            info = archive.getinfo(source)
        except KeyError:
            continue
        if not name:
            continue
        # Only the extension of the archived name is used: never its path.
        stored_name = db.new_stored_name(
            project.uuid, _text(item.get('original_name')) or name)
        target = db.stored_path(stored_name)
        with archive.open(info) as reader, open(target, 'wb') as writer:
            shutil.copyfileobj(reader, writer)
        db.save_file(StoredFile(
            None, pid, folders.get(_text(item.get('folder'))), name,
            stored_name, _text(item.get('original_name')),
            _text(item.get('mime')), info.file_size,
            _text(item.get('added_at')), uuid(item, 'files'),
            _names(item.get('tags'))), touch=False)


def _import_folders(db: Database, project_id: int,
                    entries: list[dict]) -> dict[str, int]:
    """Create the folders, parents first; returns uuid -> new id."""
    created: dict[str, int] = {}
    pending = [item for item in entries
               if _text(item.get('uuid')) and _text(item.get('name'))]
    while pending:
        remaining = []
        for item in pending:
            parent = item.get('parent')
            if parent and parent not in created:
                remaining.append(item)
                continue
            key = _text(item['uuid'])
            if key in created:
                continue
            folder = db.save_folder(Folder(
                None, project_id, created.get(parent) if parent else None,
                _text(item['name']),
                '' if db.uuid_in_use('folders', key) else key), touch=False)
            created[key] = folder.id
        if len(remaining) == len(pending):
            break   # parents missing or in a cycle: those are dropped
        pending = remaining
    return created
