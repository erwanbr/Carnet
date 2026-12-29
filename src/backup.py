# backup.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Export and import of Carnet data as a self-describing zip archive.

The archive holds `carnet.json`, the cover images under `covers/` and the
files stored in projects under `files/`. Media are described (metadata,
tags, people) but their files are not included, nor where they are on
this machine: each machine has its own media folder.

Every project and person carries a stable `uuid`, so importing the same
archive again, or one made on another machine, updates projects instead
of duplicating them: the most recently modified version wins, with
everything inside it (agenda, budget, notes, folders, files and media).
"""

from __future__ import annotations

import json
import math
import shutil
import sqlite3
import tempfile
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from .db import (DEFAULT_NAMING_TEMPLATE, EVENT, EXPENSE, INCOME, LABELS,
                 POSITION_SOURCES,
                 MEDIA_KINDS, TASK, AgendaItem, Database, Document,
                 FactCheck, Folder,
                 Media, MediaFaces, MediaRush, MediaSound, MediaVideo,
                 NOTE_STATES, Note,
                 PersonalDocument,
                 Pin, Project, Sequence,
                 StoredFile,
                 Transaction,
                 Story, Transcript, Wall, faces_uuid, now_iso, rush_uuid,
                 sound_uuid, video_uuid,
                 transcript_uuid,
                 valid_stamp)
from .contacts import contact_entry, read_contact
from .guards import clean_records
from .media import source_key
from . import photo_notes
from .richtext import MARKDOWN, PLAIN

# What a backup holds as records (checked by `guards.clean_records`).
RECORD_KEYS = ('projects', 'people', 'personal_documents', 'media')
# The time of a project being restored, until it is whole.
EPOCH = '1970-01-01T00:00:00.000Z'

FORMAT = 'carnet-backup'
VERSION = 4
DATA_FILE = 'carnet.json'
COVERS_DIR = 'covers'
FILES_DIR = 'files'
CONTENT_KEYS = ('agenda', 'transactions', 'notes', 'folders', 'files',
                'media', 'pins', 'transcripts', 'documents', 'sequences',
                'fact_checks', 'faces', 'walls', 'sounds', 'videos',
                'rushes', 'stories')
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
    left_out: list[str] = field(default_factory=list)  # forged records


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
        for item in db.media(project.id):
            used_people.update(item.people)
        exported.append({
            'uuid': project.uuid,
            'title': project.title,
            'start_date': project.start_date,
            'end_date': project.end_date,
            'summary': project.summary,
            'naming_template': project.naming_template,
            'photo_template': project.photo_template,
            'video_template': project.video_template,
            'audio_template': project.audio_template,
            'currency': project.currency,
            'exchange_rates': project.exchange_rates,
            'pitch_title': project.pitch_title,
            'cover': cover,
            'updated_at': project.updated_at,
            'meta_updated_at': project.meta_updated_at,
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
                    'role': row['role'], **contact_entry(row),
                    'notes': row['notes'],
                    'anonymous': bool(row['anonymous']),
                    'language': row['language'], 'avatar': row['avatar'],
                    'updated_at': row['updated_at']}
                   for row in people_by_id.values()
                   if everything or row['id'] in used_people],
        'media': [],  # media are inside their project, see 'projects'
        # The reporter's own documents: in a backup of everything only.
        'personal_documents': [_document_entry(d)
                               for d in db.personal_documents()]
        if everything else [],
    }
    if everything:
        for document in db.personal_documents():
            scan = db.personal_scan(document)
            if scan is not None:
                files.append((scan, f'personal/{document.uuid}/{scan.name}'))
    return data, files


def _project_content(db: Database, project: Project,
                     ) -> tuple[dict, list[tuple[Path, str]]]:
    """The agenda, budget, notes, folders, files and media of a project."""
    folder_uuids = {f.id: f.uuid for f in db.folders(project.id)}
    people_uuids = {row['id']: row['uuid'] for row in db.list_people()}
    content = {
        'agenda': [{
            'uuid': item.uuid, 'kind': item.kind, 'title': item.title,
            'day': item.day, 'start_time': item.start_time,
            'end_time': item.end_time, 'location': item.location,
            'details': item.details, 'done': item.done,
            'updated_at': item.updated_at,
        } for item in db.agenda(project.id)],
        'transactions': [{
            'uuid': line.uuid, 'kind': line.kind, 'day': line.day,
            'category': line.category, 'label': line.label,
            'amount': line.amount, 'currency': line.currency,
            'notes': line.notes, 'receipt': line.receipt,
            'updated_at': line.updated_at,
        } for line in db.transactions(project.id)],
        'notes': [{
            'uuid': note.uuid, 'day': note.day, 'title': note.title,
            'body': note.body, 'body_format': note.body_format,
            'created_at': note.created_at, 'updated_at': note.updated_at,
            'role': note.role,
        } for note in db.notes(project.id)],
        'folders': [{
            'uuid': folder.uuid, 'name': folder.name,
            'parent': folder_uuids.get(folder.parent_id),
            'updated_at': folder.updated_at, 'role': folder.role,
        } for folder in db.folders(project.id)],
        'files': [],
        'media': [_media_entry(item, people_uuids)
                  for item in db.media(project.id)],
        'pins': [{'uuid': pin.uuid, 'latitude': pin.latitude,
                  'longitude': pin.longitude, 'title': pin.title,
                  'notes': pin.notes, 'category': pin.category,
                  'updated_at': pin.updated_at}
                 for pin in db.pins(project.id)],
        'documents': [_document_entry(d) for d in db.documents(project.id)],
        'fact_checks': [{'uuid': x.uuid, 'state': x.state, 'note': x.note,
                         'updated_at': x.updated_at}
                        for x in db.fact_checks(project.id)],
        'sequences': [{'uuid': s.uuid, 'title': s.title,
                       'clips': [c.__dict__ for c in s.parts()],
                       'updated_at': s.updated_at}
                      for s in db.sequences(project.id)],
        'walls': [{'uuid': w.uuid, 'title': w.title,
                   'content': json.loads(w.content or '[]'),
                   'updated_at': w.updated_at}
                  for w in db.walls(project.id)],
        'stories': [{'uuid': s.uuid, 'title': s.title,
                     'content': json.loads(s.content or '[]'),
                     'updated_at': s.updated_at}
                    for s in db.stories(project.id)],
        'faces': [{'media_uuid': x.media_uuid,
                   'faces': json.loads(x.faces or '[]'), 'model': x.model,
                   'updated_at': x.updated_at}
                  for x in db.all_faces(project.id)],
        'sounds': [{'media_uuid': x.media_uuid,
                    'content': json.loads(x.content or '{}'),
                    'state': x.state, 'updated_at': x.updated_at}
                   for x in db.sounds(project.id)],
        'videos': [{'media_uuid': x.media_uuid, 'state': x.state,
                    'damage': x.damage, 'stops': x.stops,
                    'updated_at': x.updated_at}
                   for x in db.videos(project.id)],
        'rushes': [{'media_uuid': x.media_uuid, 'state': x.state,
                    'content': json.loads(x.content or '{}'),
                    'updated_at': x.updated_at}
                   for x in db.rushes(project.id)],
        'transcripts': [{
            'media_uuid': said.media_uuid, 'language': said.language,
            'model': said.model, 'segments': said.parts(),
            'translation': said.translated(),
            'speakers': {'labels': said.speaker_labels(),
                         'names': said.speaker_names()}
            if said.speaker_labels() is not None else None,
            'updated_at': said.updated_at,
        } for said in db.transcripts(project.id)],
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
            'updated_at': item.updated_at,
        })
    return content, stored


def _media_entry(item: Media, people_uuids: dict[int, str]) -> dict:
    entry = {name: getattr(item, name) for name in (
        'uuid', 'kind', 'rel_path', 'original_name', 'size', 'source_key',
        'checksum', 'captured_at', 'imported_at', 'camera', 'lens', 'width',
        'height', 'duration', 'latitude', 'longitude', 'caption', 'place',
        'category', 'rating', 'tags', 'label', 'updated_at',
        'position_source', 'place_auto', 'veiled', 'note', 'note_read')}
    entry['people'] = [people_uuids[pid] for pid in item.people
                       if pid in people_uuids]
    return entry


def _document_entry(document) -> dict:
    return {'uuid': document.uuid, 'kind': document.kind,
            'title': document.title, 'number': document.number,
            'expires': document.expires, 'notes': document.notes,
            'scan': document.scan, 'updated_at': document.updated_at}


def _document_values(item: dict) -> dict:
    return {'kind': _text(item.get('kind'))[:40],
            'title': _text(item.get('title')),
            'number': _text(item.get('number')),
            'expires': _clean_date(item.get('expires')) or '',
            'notes': _text(item.get('notes')),
            'scan': _text(item.get('scan'))}


def _restore_scan(db: Database, archive: zipfile.ZipFile,
                  document: PersonalDocument) -> None:
    """The scan of one's own document, if the backup holds it."""
    name = Path(document.scan).name
    document.scan = ''
    if not name:
        return
    try:
        info = archive.getinfo(f'personal/{document.uuid}/{name}')
    except KeyError:
        return
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / name
        with archive.open(info) as reader, open(source, 'wb') as writer:
            shutil.copyfileobj(reader, writer)
        db.set_personal_scan(document, source)


def export_backup(db: Database, dest: str | Path,
                  project_ids: Iterable[int] | None = None) -> int:
    """Write the backup archive to `dest` and return the project count.

    The file is written in place, without a temporary sibling: a path
    obtained through a file chooser portal only grants that one file.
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


def _rates(value: object) -> dict:
    found = {}
    if isinstance(value, dict):
        for code, entry in value.items():
            if not (isinstance(code, str) and len(code) == 3
                    and code.isalpha() and isinstance(entry, dict)):
                continue
            rate = entry.get('rate')
            if isinstance(rate, (int, float)) and not isinstance(rate, bool) \
                    and rate > 0:
                found[code.upper()] = {'rate': float(rate),
                                       'date': _text(entry.get('date')),
                                       'source': _text(entry.get('source'))}
    return found


def _entries(entry: dict, key: str) -> list[dict]:
    value = entry.get(key)
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _names(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _read_data(archive: zipfile.ZipFile,
               left_out: list[str] | None = None) -> dict:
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
    # A record whose identifier could name a path is left out (and
    # said). Only what is read as records: the places name their parent
    # region by its name, not an identifier.
    for key in RECORD_KEYS:
        if key in data:
            data[key] = clean_records(data[key], left_out)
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
                  overwrite: bool = False,
                  expect: str | None = None) -> ImportResult:
    """Merge a backup archive into the database.

    Projects are matched by `uuid`. An existing project is only replaced
    when the archive's version is newer, unless `overwrite` is set.
    `expect`: the uuid of the only project the archive may hold (a
    border vault's); anything else raises BackupError. Nothing is
    changed when it fails.
    """
    result = ImportResult()
    try:
        archive_file = zipfile.ZipFile(source)
    except (zipfile.BadZipFile, OSError) as error:
        raise BackupError(f'cannot read {source}: {error}') from error

    # All or nothing: what was here comes back if the archive turns out
    # to be damaged half way (a project is emptied before it is filled).
    before = sqlite3.connect(':memory:')
    db.conn.backup(before)
    try:
        with archive_file as archive:
            try:
                _import_data(db, archive,
                             _read_data(archive, result.left_out),
                             result, overwrite, expect)
            except BackupError:
                raise
            except Exception as error:  # noqa: BLE001 - nothing half done
                raise BackupError(f'cannot restore {source}: {error}') \
                    from error
    except BaseException:
        if db.conn.in_transaction:
            db.conn.rollback()
        before.backup(db.conn)
        raise
    finally:
        before.close()
    return result


def _text_or_none(value: object) -> str | None:
    return value[:200] if isinstance(value, str) and value else None


def _coordinate(value: object, limit: float) -> float | None:
    """A latitude (`limit` 90) or longitude (180) from a backup; None if
    it is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if -limit <= value <= limit else None


def _import_data(db: Database, archive: zipfile.ZipFile, data: dict,
                 result: ImportResult, overwrite: bool,
                 expect: str | None = None) -> None:
    if expect is not None:
        projects = [entry.get('uuid') if isinstance(entry, dict) else None
                    for entry in data.get('projects', [])]
        if projects != [expect]:
            raise BackupError('the archive is not the project of its vault')
    # What has no time of its own (older backups) is as old as the
    # backup: never more recent than what was changed since.
    made = _stamp(data.get('exported_at'), '')
    people: dict[str, int] = {}
    for entry in data.get('people', []):
        if not isinstance(entry, dict) or not entry.get('uuid'):
            continue
        uuid = entry['uuid']
        into = db.merged_into(uuid)
        if into and db.person_id(into) is not None:
            people[uuid] = db.person_id(into)   # merged here into them
            continue
        when = _stamp(entry.get('updated_at'), made)
        here = db.person_updated_at(uuid)
        if here is not None and here >= when:
            people[uuid] = db.person_id(uuid)     # the one here is newer
            continue
        found, notes = read_contact(entry, _text(entry.get('notes')))
        people[uuid] = db.upsert_person(
            uuid, _text(entry.get('name')),
            _text(entry.get('role')), notes, updated_at=when, **found,
            anonymous=None if 'anonymous' not in entry
            else bool(entry['anonymous']),
            language=None if 'language' not in entry
            else _text(entry['language']),
            avatar=None if 'avatar' not in entry
            else _text(entry['avatar'])[:64])

    mine = {d.uuid: d for d in db.personal_documents()}
    for item in data.get('personal_documents', []):
        if not isinstance(item, dict) or not _text(item.get('uuid')):
            continue
        local = mine.get(_text(item['uuid']))
        if local is not None and local.updated_at >= _text(
                item.get('updated_at')):
            continue                # the one here is as recent
        document = PersonalDocument(
            local.id if local else None, **_document_values(item),
            uuid=_text(item['uuid']),
            updated_at=_stamp(item.get('updated_at'), made))
        _restore_scan(db, archive, document)
        db.save_personal_document(document, stamp=False)

    # Places: their kind, region and position, where unknown here.
    for entry in data.get('places', []):
        if isinstance(entry, dict) and isinstance(entry.get('name'), str):
            db.complete_place(entry['name'], _text_or_none(entry.get('kind')),
                              _text_or_none(entry.get('parent')),
                              _coordinate(entry.get('latitude'), 90),
                              _coordinate(entry.get('longitude'), 180))
    for entry in data.get('projects', []):
        if not isinstance(entry, dict) or not _text(entry.get('title')):
            raise BackupError('a project in the backup has no title')
        _import_project(db, archive, entry, people, result, overwrite,
                        made)


def _stamp(value: object, fallback: str) -> str:
    """A time read in a backup if it is one, else `fallback` (else now)."""
    if isinstance(value, str) and not valid_stamp(value) and value:
        try:        # 'exported_at': ISO to the second, with its offset
            moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if moment.tzinfo is not None:
                value = moment.astimezone(timezone.utc).isoformat(
                    timespec='milliseconds').replace('+00:00', 'Z')
        except ValueError:
            pass
    return value if valid_stamp(value) else (fallback or now_iso())


def _import_project(db: Database, archive: zipfile.ZipFile, entry: dict,
                    people: dict[str, int], result: ImportResult,
                    overwrite: bool, made: str = '') -> None:
    uuid = _text(entry.get('uuid'))
    updated_at = _stamp(entry.get('updated_at'), made)
    meta_updated_at = _stamp(entry.get('meta_updated_at'), updated_at)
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
        root_dir=existing.root_dir if existing else '',
        naming_template=(_text(entry.get('naming_template'))
                         or DEFAULT_NAMING_TEMPLATE),
        cover_path=_extract_cover(db, archive, _text(entry.get('cover'))),
        uuid=uuid,
        # Its own time once it is whole: a restoring stopped half way
        # is done again, never taken for the newer version.
        updated_at=existing.updated_at if existing else EPOCH,
        meta_updated_at=existing.meta_updated_at if existing else EPOCH,
        places=_names(entry.get('places')),
        tags=_names(entry.get('tags')),
        photo_template=_text(entry.get('photo_template')),
        video_template=_text(entry.get('video_template')),
        audio_template=_text(entry.get('audio_template')),
        currency=_text(entry.get('currency')).upper()[:3],
        exchange_rates=_rates(entry.get('exchange_rates')),
        pitch_title=_text(entry.get('pitch_title')))

    links = []
    for link in entry.get('people', []):
        if isinstance(link, dict) and link.get('person_uuid') in people:
            links.append((people[link['person_uuid']],
                          _text(link.get('role'))))

    db.save_project(project, touch=False, person_links=links)
    # Backups before version 4 gave the media folder: use it if this
    # machine has none for the project and the folder is here.
    old_root = _text(entry.get('root_dir'))
    if (old_root and not db.media_root(project.uuid)
            and Path(old_root).is_dir()):
        db.set_media_root(project.uuid, old_root)
    if any(key in entry for key in CONTENT_KEYS):
        # Older backups have no content: what is here is then kept.
        removed = db.clear_project_content(project.id,
                                           with_media='media' in entry)
        _import_content(db, archive, project, entry, people,
                        updated_at)
        db.remove_stored(removed)
    db.set_project_times(project.id, updated_at, meta_updated_at)
    if existing:
        if existing.cover_path != project.cover_path:
            db.remove_cover(existing.cover_path)
        result.updated += 1
    else:
        result.created += 1


def _import_content(db: Database, archive: zipfile.ZipFile,
                    project: Project, entry: dict,
                    people: dict[str, int], made: str = '') -> None:
    """Restore what a backup holds inside a project (already emptied).

    Each record keeps the time it was changed (else the project's, as
    old as the backup): restoring an old backup never makes it newer
    than what other computers changed since.
    """
    pid = project.id
    seen: set[str] = set()

    def when(item: dict) -> str:
        return _stamp(item.get('updated_at'), made)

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
            item.get('done') is True, uuid(item, 'agenda'),
            updated_at=when(item)), touch=False)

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
            _text(item.get('notes')), uuid(item, 'transactions'),
            receipt=_text(item.get('receipt')), updated_at=when(item)),
            touch=False)

    for item in _entries(entry, 'notes'):
        db.save_note(Note(
            None, pid, _clean_date(item.get('day')),
            _text(item.get('title')), _text(item.get('body')),
            _text(item.get('created_at')), when(item),
            uuid(item, 'notes'),
            MARKDOWN if item.get('body_format') == MARKDOWN else PLAIN,
            _text(item.get('role'))[:80]), touch=False)

    folders = _import_folders(db, pid, _entries(entry, 'folders'), when)
    _import_media(db, pid, _entries(entry, 'media'), people, uuid, when)
    for item in _entries(entry, 'pins'):
        lat = _number(item.get('latitude'), float, None)
        lon = _number(item.get('longitude'), float, None)
        if lat is not None and lon is not None and -90 <= lat <= 90 \
                and -180 <= lon <= 180:
            db.save_pin(Pin(None, pid, lat, lon, _text(item.get('title')),
                            _text(item.get('notes')), uuid(item, 'pins'),
                            category=_text(item.get('category'))[:40],
                            updated_at=when(item)),
                        touch=False)

    for item in _entries(entry, 'documents'):
        db.save_document(Document(None, pid, **_document_values(item),
                                  uuid=uuid(item, 'documents'),
                                  updated_at=when(item)),
                         touch=False)

    for item in _entries(entry, 'fact_checks'):
        # Its uuid is the sentence's key: without it, it means nothing.
        key = uuid(item, 'fact_checks')
        state = _text(item.get('state'))
        if key:
            db.save_fact_check(FactCheck(
                None, pid, state if state in ('checked', 'wrong') else '',
                _text(item.get('note')), key, when(item)), touch=False)

    for item in _entries(entry, 'sequences'):
        sequence = Sequence(None, pid, _text(item.get('title')),
                            uuid=uuid(item, 'sequences'),
                            updated_at=when(item))
        clips = item.get('clips')
        sequence.clips = json.dumps(clips if isinstance(clips, list) else [])
        sequence.set_parts(sequence.parts())
        db.save_sequence(sequence, touch=False)

    from . import wall
    for item in _entries(entry, 'walls'):
        db.save_wall(Wall(
            None, pid, _text(item.get('title')),
            wall.dump(wall.parse(json.dumps(item.get('content')))),
            uuid(item, 'walls'), when(item)), touch=False)

    from . import story
    for item in _entries(entry, 'stories'):
        db.save_story(Story(
            None, pid, _text(item.get('title')),
            story.dump(story.parse(json.dumps(item.get('content')))),
            uuid(item, 'stories'), when(item)), touch=False)

    from . import faces
    for item in _entries(entry, 'faces'):
        media_uuid = _text(item.get('media_uuid'))
        found = item.get('faces')
        if not media_uuid or not isinstance(found, list):
            continue
        db.save_faces(MediaFaces(
            None, pid, media_uuid, faces.dump(faces.parse(json.dumps(found))),
            _text(item.get('model'))[:80], faces_uuid(media_uuid),
            when(item)), touch=False)

    from . import sound_check
    for item in _entries(entry, 'sounds'):
        media_uuid = _text(item.get('media_uuid'))
        if not media_uuid:
            continue
        state = _text(item.get('state'))
        db.save_sound(MediaSound(
            None, pid, media_uuid, sound_check.dump(sound_check.parse(
                json.dumps(item.get('content')))),
            state if state in sound_check.STATES else '',
            sound_uuid(media_uuid), when(item)), touch=False)

    from . import video_check
    for item in _entries(entry, 'videos'):
        media_uuid = _text(item.get('media_uuid'))
        if not media_uuid:
            continue
        damage = _text(item.get('damage'))
        db.save_video(MediaVideo(
            None, pid, media_uuid,
            'fine' if item.get('state') == 'fine' else '',
            damage if damage in video_check.DAMAGES else '',
            max(0.0, _number(item.get('stops'), float, 0.0)),
            video_uuid(media_uuid), when(item)), touch=False)

    from . import rushes
    for item in _entries(entry, 'rushes'):
        media_uuid = _text(item.get('media_uuid'))
        if not media_uuid:
            continue
        chosen = rushes.parse(json.dumps(item.get('content')),
                              _text(item.get('state')))
        db.save_rush(MediaRush(
            None, pid, media_uuid, chosen.state, rushes.dump(chosen),
            rush_uuid(media_uuid), when(item)), touch=False)

    for item in _entries(entry, 'transcripts'):
        media_uuid = _text(item.get('media_uuid'))
        if not media_uuid:
            continue
        said = Transcript(None, pid, media_uuid, _text(item.get('language')),
                          _text(item.get('model')),
                          uuid=transcript_uuid(media_uuid),
                          updated_at=when(item))
        segments = item.get('segments')
        said.segments = json.dumps(segments if isinstance(segments, list)
                                   else [])
        said.set_parts(said.parts())
        translation = item.get('translation')
        if isinstance(translation, list) and len(translation) == 2 and \
                isinstance(translation[0], str) and \
                isinstance(translation[1], list):
            said.set_translation(translation[0],
                                 [_text(t) for t in translation[1]])
            if said.translated() is None:
                said.translation = ''
        speakers = item.get('speakers')
        if isinstance(speakers, dict) and \
                isinstance(speakers.get('labels'), list):
            names = speakers.get('names')
            said.set_speakers(
                [n for n in speakers['labels'] if isinstance(n, int)],
                {int(k): _text(v) for k, v in names.items()
                 if str(k).isdigit()} if isinstance(names, dict) else {})
            if said.speaker_labels() is None:
                said.speakers = ''
        db.save_transcript(said, touch=False)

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
            _names(item.get('tags')), updated_at=when(item)), touch=False)


def _import_folders(db: Database, project_id: int, entries: list[dict],
                    when=lambda _item: '') -> dict[str, int]:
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
                '' if db.uuid_in_use('folders', key) else key,
                updated_at=when(item), role=_text(item.get('role'))[:80]),
                touch=False)
            created[key] = folder.id
        if len(remaining) == len(pending):
            break   # parents missing or in a cycle: those are dropped
        pending = remaining
    return created


def _number(value: object, kind: type, default=0):
    """A number of a backup (`default` if it is none, infinite, or too
    large for the database)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or abs(value) > 2 ** 62:
        return default
    return kind(value)


def _import_media(db: Database, project_id: int, entries: list[dict],
                  people: dict[str, int], uuid,
                  when=lambda _item: '') -> None:
    """Media records (their files stay where each machine keeps them)."""
    items = []
    for item in entries:
        rel_path = _text(item.get('rel_path')).strip()
        kind = item.get('kind')
        if not rel_path or kind not in MEDIA_KINDS or rel_path.startswith(
                '/') or '..' in rel_path.split('/'):
            continue
        latitude = item.get('latitude')
        longitude = item.get('longitude')
        position_ok = (_number(latitude, float, None) is not None
                       and _number(longitude, float, None) is not None)
        captured = _text(item.get('captured_at'))
        try:
            datetime.fromisoformat(captured)
        except ValueError:
            captured = ''
        size = max(0, _number(item.get('size'), int))
        name = _text(item.get('original_name')) or Path(rel_path).name
        items.append(Media(
            None, project_id, kind, rel_path, name, size,
            _text(item.get('source_key')) or source_key(name, size),
            _text(item.get('checksum')), captured,
            _text(item.get('imported_at')), _text(item.get('camera')),
            _text(item.get('lens')), max(0, _number(item.get('width'), int)),
            max(0, _number(item.get('height'), int)),
            max(0.0, _number(item.get('duration'), float, 0.0)),
            float(latitude) if position_ok else None,
            float(longitude) if position_ok else None,
            _text(item.get('caption')), _text(item.get('place')),
            _text(item.get('category')),
            min(5, max(-1, _number(item.get('rating'), int))),
            uuid(item, 'media'), _names(item.get('tags')),
            [people[p] for p in _names(item.get('people')) if p in people],
            label=item.get('label') if item.get('label') in LABELS else '',
            updated_at=when(item),
            position_source=item.get('position_source')
            if item.get('position_source') in POSITION_SOURCES else '',
            place_auto=item.get('place_auto') is True,
            veiled=item.get('veiled') is True,
            note=item.get('note') if item.get('note') in NOTE_STATES
            else '',
            note_read=photo_notes.clean(_text(item.get('note_read')))))
    db.save_media(items, touch=False)
