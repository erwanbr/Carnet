# sync.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Synchronising Carnet between machines through a shared folder.

The folder is shared by a tool such as Syncthing. Each machine only ever
writes in its own sub-folder, `devices/<device id>/`:

* `state.json`: everything that is synchronised (projects, people,
  agenda, budget, notes, folders, files, media descriptions) with the time
  each record changed, and the deletions it knows of;
* `files/<uuid>/<name>`: the documents of the Files tabs;
* `covers/<project uuid>.<ext>`: the covers;
* `thumbnails/<media uuid>.jpg`: thumbnails of the media, if this machine
  shares them (an option): the others show them before their media are
  linked. Thumbnails shared by others are always taken.

It reads the sub-folders of the other machines and merges them record by
record: the most recent change wins and deletions are applied. When the
text of a note changed on both sides since they last agreed, the local
text is kept as a copy marked as a conflict. Nothing written by two
machines is ever the same file, so the sharing tool never sees conflicts.

Never synchronised: the database file itself, media files and where they
are (each machine has its own media folder), and the settings of each
machine. This module does not import GTK.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
from dataclasses import dataclass, field, fields
from gettext import gettext as _
from pathlib import Path
from uuid import uuid4

from .backup import _clean_date, _names, _text, _time
from .contacts import contact_entry, read_contact
from .db import (EVENT, EXPENSE, INCOME, LABELS, MEDIA_KINDS,
                 POSITION_SOURCES, TASK,
                 AgendaItem, Database, Document, FactCheck, Folder, Media,
                 MediaFaces, MediaRush, MediaSound, MediaVideo,
                 NOTE_STATES, Note,
                 PersonalDocument, Pin, Project, Sequence, StoredFile,
                 Story, Transcript, Wall, transcript_uuid, faces_uuid,
                 rush_uuid, sound_uuid, video_uuid,
                 Transaction, now_iso, observe_time, safe_filename)
from .guards import clean_records, valid_id, valid_stamp
from .richtext import MARKDOWN, PLAIN
from .trash import keep

FORMAT = 'carnet-sync'
VERSION = 1
DEVICES = 'devices'
STATE = 'state.json'
# Syncthing ignores its own temporary names: a half-written state is
# never sent to the other machines.
TEMPORARY = '.syncthing.state.json.tmp'

# kind -> (record class, table)
RECORDS = {
    'agenda': (AgendaItem, 'agenda'),
    'transaction': (Transaction, 'transactions'),
    'note': (Note, 'notes'),
    'folder': (Folder, 'folders'),
    'file': (StoredFile, 'files'),
    'media': (Media, 'media'),
    'pin': (Pin, 'pins'),
    'transcript': (Transcript, 'transcripts'),
    'document': (Document, 'documents'),
    'sequence': (Sequence, 'sequences'),
    'fact_check': (FactCheck, 'fact_checks'),
    'faces': (MediaFaces, 'media_faces'),
    'wall': (Wall, 'walls'),
    'sound': (MediaSound, 'media_sounds'),
    'video': (MediaVideo, 'media_videos'),
    'rush': (MediaRush, 'media_rushes'),
    'story': (Story, 'stories'),
}
# Fields that belong to this machine only, never sent.
LOCAL_FIELDS = {'id', 'project_id', 'stored_name', 'parent_id', 'folder_id'}


class SyncError(Exception):
    """The shared folder cannot be used (the message says why)."""


@dataclass
class Device:
    """Another machine seen in the shared folder."""

    id: str
    name: str
    written_at: str


# What Carnet writes beside the media files (xmp.fields_for): a change of
# one of them from another computer is written into the sidecars here.
WRITTEN_FIELDS = ('caption', 'tags', 'place', 'people', 'rating', 'label',
                  'latitude', 'longitude', 'captured_at')
# Of a media, what belongs to this computer's copy of its file: another
# program (or an earlier Carnet) may write into it, so the checksum and size
# of another computer's copy are never taken (they would make this one
# look damaged or rewritten, see integrity). A new media takes them.
OWN_FIELDS = ('checksum', 'size')


@dataclass
class SyncReport:
    """What a synchronisation did."""

    changed: set[tuple[str, str]] = field(default_factory=set)
    deleted_projects: set[str] = field(default_factory=set)
    # Media whose metadata written into their files (caption, rating…)
    # changed: written here too (see metadata_writer).
    media_written: set[str] = field(default_factory=set)
    conflicts: int = 0
    waiting: int = 0            # records whose file has not arrived yet
    wrote: bool = False
    devices: list[Device] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def projects_changed(self) -> set[str]:
        return {project for project, _kind in self.changed}


# -- this machine ---------------------------------------------------------

def device_id(db: Database) -> str:
    """The identity of this machine (made once, then kept)."""
    value = db.get_setting('device_id')
    if not value:
        value = uuid4().hex
        db.set_setting('device_id', value)
    return value


def host_name() -> str:
    """The computer's name: its "pretty" name if it has one, else its host
    name."""
    try:
        text = Path('/etc/machine-info').read_text()
    except OSError:
        text = ''
    for line in text.splitlines():
        key, _sep, value = line.partition('=')
        if key.strip() == 'PRETTY_HOSTNAME' and value.strip(' "\''):
            return value.strip(' "\'')
    return socket.gethostname()


def device_name(db: Database) -> str:
    return db.get_setting('device_name') or host_name()


def sync_folder(db: Database) -> str:
    return db.get_setting('sync_folder')


def check_folder(folder: str | Path, db: Database) -> Path:
    """The shared folder, if it can be used; raises SyncError."""
    if not folder:
        raise SyncError(_('No shared folder chosen'))
    folder = Path(folder)
    if not folder.is_dir():
        raise SyncError(_('The shared folder is missing: %s') % folder)
    if db.path is not None:
        data = db.path.parent.resolve()
        here = folder.resolve()
        if here == data or data in here.parents or here in data.parents:
            raise SyncError(_('The shared folder must not hold Carnet’s own '
                              'data folder, nor be inside it'))
    return folder


def list_devices(folder: str | Path, own: str = '') -> list[Device]:
    """The machines that wrote in the shared folder (but this one)."""
    devices = []
    root = Path(folder) / DEVICES
    if not root.is_dir():
        return devices
    for path in sorted(root.iterdir()):
        if path.name == own or not (path / STATE).is_file():
            continue
        state = _read_state(path)
        if state is not None:
            info = state.get('device', {})
            devices.append(Device(path.name, _text(info.get('name'))
                                  or path.name[:8],
                                  _text(state.get('written_at'))))
    return devices


# -- writing this machine's state ----------------------------------------

def _digest(data) -> str:
    text = json.dumps(data, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _record_data(record, project_uuid: str, folders: dict[int, str],
                 people: dict[int, str]) -> dict:
    data = {f.name: getattr(record, f.name) for f in fields(record)
            if f.name not in LOCAL_FIELDS}
    data['project'] = project_uuid
    if isinstance(record, Folder):
        data['parent'] = folders.get(record.parent_id)
    elif isinstance(record, StoredFile):
        data['folder'] = folders.get(record.folder_id)
    elif isinstance(record, Media):
        data['people'] = [people[p] for p in record.people if p in people]
    return data


def _document_fields(data: dict) -> dict:
    """What a document of another machine says, cleaned."""
    return {'kind': _text(data.get('kind'))[:40],
            'title': _text(data.get('title')),
            'number': _text(data.get('number')),
            'expires': _clean_date(data.get('expires')) or '',
            'notes': _text(data.get('notes')),
            'scan': _text(data.get('scan'))}


def _personal_data(document) -> dict:
    return {f.name: getattr(document, f.name) for f in fields(document)
            if f.name != 'id'}


def _person_data(row) -> dict:
    return {'uuid': row['uuid'], 'name': row['name'], 'role': row['role'],
            **contact_entry(row), 'notes': row['notes'],
            'updated_at': row['updated_at'],
            'anonymous': bool(row['anonymous']),
            'language': row['language'], 'avatar': row['avatar']}


def build_state(db: Database) -> tuple[dict, list, list]:
    """This machine's state, with the files and covers to share.

    Returns (state, [(stored file path, uuid, name)],
    [(cover path, project uuid)]).
    """
    people = {row['id']: row['uuid'] for row in db.list_people()}
    state = {
        'format': FORMAT,
        'version': VERSION,
        'people': [_person_data(row) for row in db.list_people()],
        # Twins said to be different people: never offered again, here
        # or over there.
        'distinct_people': sorted(sorted(p)
                                  for p in db.distinct_people()),
        'projects': [],
        'records': {kind: [] for kind in RECORDS},
        'personal_documents': [_personal_data(d)
                               for d in db.personal_documents()],
        'deletions': [_deletion_data(row) for row in db.deletions()],
    }
    blobs, covers = [], []
    # The scans of one's own documents travel like the files of Files.
    for document, data in zip(db.personal_documents(),
                              state['personal_documents']):
        scan = db.personal_scan(document)
        if scan is not None:
            blobs.append((scan, document.uuid, scan.name))
            data['scan_size'] = scan.stat().st_size
    for project in db.list_projects():
        cover = ''
        if project.cover_path and Path(project.cover_path).is_file():
            cover = Path(project.cover_path).suffix.lower()
            covers.append((Path(project.cover_path), project.uuid))
        state['projects'].append({
            'uuid': project.uuid, 'title': project.title,
            'start_date': project.start_date, 'end_date': project.end_date,
            'summary': project.summary,
            'naming_template': project.naming_template,
            'photo_template': project.photo_template,
            'video_template': project.video_template,
            'audio_template': project.audio_template,
            'currency': project.currency,
            'exchange_rates': project.exchange_rates,
            'pitch_title': project.pitch_title,
            'places': project.places, 'tags': project.tags,
            'people': [{'person': link['person_uuid'], 'role': link['role']}
                       for link in db.person_links(project.id)],
            'cover': cover,
            'updated_at': project.updated_at,
            'meta_updated_at': project.meta_updated_at,
        })
        folders = {f.id: f.uuid for f in db.folders(project.id)}
        lists = {
            'agenda': db.agenda(project.id),
            'transaction': db.transactions(project.id),
            'note': db.notes(project.id),
            'folder': db.folders(project.id),
            'file': db.files(project.id),
            'media': db.media(project.id),
            'pin': db.pins(project.id),
            'transcript': db.transcripts(project.id),
            'document': db.documents(project.id),
            'sequence': db.sequences(project.id),
            'fact_check': db.fact_checks(project.id),
            'faces': db.all_faces(project.id),
            'wall': db.walls(project.id),
            'sound': db.sounds(project.id),
            'video': db.videos(project.id),
            'rush': db.rushes(project.id),
            'story': db.stories(project.id),
        }
        for kind, records in lists.items():
            for record in records:
                if kind == 'file':
                    path = db.stored_path(record)
                    if path is None or not path.is_file():
                        continue
                    blobs.append((path, record.uuid,
                                  safe_filename(record.name)))
                data = _record_data(record, project.uuid, folders, people)
                if kind == 'file':
                    # The size the others check is the file's real one.
                    data['size'] = path.stat().st_size
                state['records'][kind].append(data)
    return state, blobs, covers


def _write_state(own: Path, state: dict, db: Database) -> bool:
    """Write `state.json` if the state changed; True if written."""
    digest = _digest(state)
    if digest == db.get_setting('state_digest') and (own / STATE).is_file():
        return False
    state = {**state, 'written_at': now_iso()}
    temporary = own / TEMPORARY
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=1),
                         encoding='utf-8')
    os.replace(temporary, own / STATE)
    db.set_setting('state_digest', digest)
    return True


def _share_thumbnails(own: Path, db: Database, share: bool) -> None:
    """Keep this machine's thumbnails in the shared folder (or none)."""
    target = own / 'thumbnails'
    if not share:
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        return
    target.mkdir(exist_ok=True)
    wanted = set()
    for project in db.list_projects():
        for item in db.media(project.id):
            for extension in ('.jpg', '.png'):
                source = db.thumbnails_dir / f'{item.uuid}{extension}'
                if source.is_file():
                    wanted.add(source.name)
                    copy = target / source.name
                    if not copy.is_file() or \
                            copy.stat().st_size != source.stat().st_size:
                        shutil.copyfile(source, copy)
                    break
    for old in target.iterdir():
        if old.name not in wanted:
            old.unlink(missing_ok=True)


def _share_files(own: Path, blobs: list, covers: list) -> None:
    """Keep the shared copies of documents and covers up to date."""
    files_dir = own / 'files'
    files_dir.mkdir(exist_ok=True)
    wanted = set()
    for path, uuid, name in blobs:
        if not valid_id(uuid):
            continue
        wanted.add(uuid)
        target = files_dir / uuid / name
        if target.is_file() and target.stat().st_size == path.stat().st_size:
            continue
        if (files_dir / uuid).is_dir():
            shutil.rmtree(files_dir / uuid)
        target.parent.mkdir(parents=True)
        shutil.copyfile(path, files_dir / uuid / f'.{name}.part')
        os.replace(files_dir / uuid / f'.{name}.part', target)
    for old in files_dir.iterdir():
        if old.name not in wanted:
            shutil.rmtree(old, ignore_errors=True)
    covers_dir = own / 'covers'
    covers_dir.mkdir(exist_ok=True)
    wanted = set()
    for path, project_uuid in covers:
        name = f'{project_uuid}{path.suffix.lower()}'
        wanted.add(name)
        target = covers_dir / name
        if not target.is_file() or \
                target.stat().st_size != path.stat().st_size:
            shutil.copyfile(path, target)
    for old in covers_dir.iterdir():
        if old.name not in wanted:
            old.unlink(missing_ok=True)


# -- reading the others' ----------------------------------------------------

def _read_state(device_dir: Path) -> dict | None:
    try:
        data = json.loads((device_dir / STATE).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get('format') != FORMAT or \
            not isinstance(data.get('version'), int) or \
            data['version'] > VERSION:
        return None
    # Nothing it names may become a path out of Carnet's folders.
    dropped: list[str] = []
    data = clean_records(data, dropped, stamps=True)
    if dropped:
        data['_dropped'] = dropped
    return data


def _role(data: dict, local) -> str:
    """The role of a folder or note (see `roles`); one from an older
    Carnet, which does not know it, keeps the one here."""
    if 'role' in data:
        return _text(data['role'])[:80]
    return local.role if local is not None else ''


def _deletion_data(row) -> dict:
    data = {'uuid': row['uuid'], 'kind': row['kind'],
            'project': row['project_uuid'], 'deleted_at': row['deleted_at']}
    if row['into_uuid']:
        data['into'] = row['into_uuid']
    if row['files']:
        try:
            data['files'] = json.loads(row['files'])
        except ValueError:
            pass
    return data


def _flag(data: dict, key: str) -> bool | None:
    """A yes/no of another machine; None when it does not know it yet
    (an older Carnet): the local value is kept."""
    return bool(data[key]) if key in data else None


def _marks(data: dict, local: Media | None) -> tuple[bool, str, str]:
    """The veil of a media and what makes it a note: ours kept when an
    older Carnet, which does not know them, sends it."""
    from . import photo_notes
    ours = local or Media(None, 0, '', '', '', 0, '')
    veiled = data['veiled'] is True if 'veiled' in data else ours.veiled
    if 'note' not in data:
        return veiled, ours.note, ours.note_read
    note = data.get('note')
    return (veiled, note if note in NOTE_STATES else '',
            photo_notes.clean(_text(data.get('note_read'))))


def _dicts(value) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] \
        if isinstance(value, list) else []


def _number(value, kind: type, default=0):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return kind(value)


def _currency(value) -> str:
    text = _text(value).upper()
    return text if len(text) == 3 and text.isalpha() else ''


def _rates(value) -> dict:
    """Exchange rates as stored in a project, the others dropped."""
    found = {}
    if not isinstance(value, dict):
        return found
    for code, entry in value.items():
        if not _currency(code) or not isinstance(entry, dict):
            continue
        rate = _number(entry.get('rate'), float, 0.0)
        if rate > 0:
            found[_currency(code)] = {'rate': rate,
                                      'date': _text(entry.get('date')),
                                      'source': _text(entry.get('source'))}
    return found


# What every version writes of a person (the others: when they do).
_PERSON_KEYS = ('uuid', 'name', 'role', 'notes', 'updated_at', 'anonymous')


def _shared(kind: str, data: dict) -> dict:
    """A record as every computer has it (see OWN_FIELDS)."""
    if kind != 'media':
        return data
    return {key: value for key, value in data.items()
            if key not in OWN_FIELDS}


def _newer(theirs: dict, ours: dict, stamp: str = 'updated_at') -> bool:
    """Whether their version wins: later, or the same time and the larger
    content (so that every machine makes the same choice)."""
    a, b = _text(theirs.get(stamp)), _text(ours.get(stamp))
    if a and not valid_stamp(a):
        return False                # never a forged or mad time
    if a != b:
        return a > b
    return _digest(theirs) > _digest(ours)


class _Merger:
    """Merges the state of one other machine into the database."""

    def __init__(self, db: Database, device_dir: Path, state: dict,
                 report: SyncReport, own_name: str):
        self.db = db
        self.dir = device_dir
        self.state = state
        self.report = report
        self.own_name = own_name
        self.people: dict[str, int] = {}
        self.projects: dict[str, Project] = {}
        # Put away in border mode here: what others have of them is left.
        self.hidden = db.hidden_projects()

    def run(self) -> None:
        for stamp in (self.state.get('written_at'),):
            observe_time(_text(stamp))
        self._people()
        self._distinct()
        self._projects()
        records = self.state.get('records')
        records = records if isinstance(records, dict) else {}
        self._folders(_dicts(records.get('folder')))
        self._personal_documents()
        for kind in ('agenda', 'transaction', 'note', 'file', 'media',
                     'pin', 'transcript', 'document', 'sequence',
                     'fact_check', 'faces', 'wall', 'sound', 'video',
                     'rush', 'story'):
            for data in _dicts(records.get(kind)):
                try:
                    self._record(kind, data)
                except (OSError, ValueError, TypeError) as error:
                    self.report.errors.append(f'{kind}: {error}')
        self._deletions()
        self._thumbnails(records)

    def _thumbnails(self, records: dict) -> None:
        """Take the other machine's thumbnails of media lacking one here."""
        shared = self.dir / 'thumbnails'
        if not shared.is_dir():
            return
        folder = self.db.thumbnails_dir
        for data in _dicts(records.get('media')):
            uuid = _text(data.get('uuid'))
            if not uuid or not uuid.isalnum() or any(
                    (folder / f'{uuid}{e}').is_file()
                    for e in ('.jpg', '.png')):
                continue
            for extension in ('.jpg', '.png'):
                source = shared / f'{uuid}{extension}'
                if source.is_file():
                    folder.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, folder / source.name)
                    self.report.changed.add((_text(data.get('project')),
                                             'media'))
                    break

    # people and projects

    def _distinct(self) -> None:
        """The pairs of twins said over there to be different people."""
        pairs = self.state.get('distinct_people')
        if not isinstance(pairs, list):
            return
        if self.db.add_distinct(
                frozenset(pair) for pair in pairs[:10000]
                if isinstance(pair, list) and len(pair) == 2
                and all(valid_id(uuid) for uuid in pair)
                and pair[0] != pair[1]):
            self.report.changed.add(('', 'people'))

    def _crossed_merges(self) -> None:
        """Two people merged each into the other, here and over there
        (one duplicate merged on two computers, each keeping another
        record): the one with the smaller uuid is kept everywhere. Where
        the other was kept, the merge done here is forgotten, so that the
        one kept comes back from over there and the other is merged into
        it (see `_deletions`)."""
        merged = self.db.merged_people()
        for data in _dicts(self.state.get('deletions')):
            uuid = _text(data.get('uuid'))
            into = _text(data.get('into'))
            if _text(data.get('kind')) != 'person' or not valid_id(into) \
                    or uuid == into or merged.get(into) != uuid:
                continue
            keep = min(uuid, into)
            if keep == into and self.db.person_id(uuid) is not None:
                self.db.forget_merge(into)
                merged.pop(into, None)

    def _people(self) -> None:
        self._crossed_merges()
        local = {row['uuid']: row for row in self.db.list_people()}
        merged = self.db.merged_people()
        for data in _dicts(self.state.get('people')):
            uuid = _text(data.get('uuid'))
            if not uuid:
                continue
            observe_time(_text(data.get('updated_at')))
            if uuid in merged:
                continue            # merged here into another person
            mine = local.get(uuid)
            ours = None
            if mine is not None:
                # What they would have written of the person here.
                ours = {key: value
                        for key, value in _person_data(mine).items()
                        if key in data or key in _PERSON_KEYS}
            if ours is None or _newer(data, ours):
                found, notes = read_contact(data, _text(data.get('notes')),
                                            mine)
                self.people[uuid] = self.db.upsert_person(
                    uuid, _text(data.get('name')), _text(data.get('role')),
                    notes, _text(data.get('updated_at')),
                    _flag(data, 'anonymous'),
                    _text(data['language']) if 'language' in data
                    else None,
                    _text(data['avatar'])[:64] if 'avatar' in data
                    else None, **found)
                self.report.changed.add(('', 'people'))
            else:
                self.people[uuid] = mine['id']
        for row in self.db.list_people():
            self.people.setdefault(row['uuid'], row['id'])
        # Those merged: what is linked to them goes to who they became.
        for uuid, into in merged.items():
            if into in self.people:
                self.people.setdefault(uuid, self.people[into])

    def _personal_documents(self) -> None:
        """The reporter's own documents, shared by every reportage."""
        mine = {d.uuid: d for d in self.db.personal_documents()}
        for data in _dicts(self.state.get('personal_documents')):
            uuid = _text(data.get('uuid'))
            when = _text(data.get('updated_at'))
            if not uuid or not when:
                continue
            observe_time(when)
            if self.db.deleted_at(uuid) >= when:
                continue
            local = mine.get(uuid)
            size = _number(data.get('scan_size'), int, -1)
            if local is not None and not _newer(
                    data, {**_personal_data(local),
                           'scan_size': data.get('scan_size')}):
                if local.scan and self.db.personal_scan(local) is None:
                    self._take_scan(local, size)    # arrived since
                continue
            document = PersonalDocument(
                local.id if local else None, **_document_fields(data),
                uuid=uuid, updated_at=when)
            document.scan = safe_filename(document.scan) \
                if document.scan else ''
            self._take_scan(document, size)
            self.db.save_personal_document(document, stamp=False)
            self.report.changed.add(('', 'personal_document'))

    def _take_scan(self, document: PersonalDocument, size: int) -> None:
        """Copy the scan the other machine shared, whole only."""
        if not document.scan:
            self.db.set_personal_scan(document, None)
            return
        name = document.scan
        shared = self.dir / 'files' / document.uuid / name
        here = self.db.personal_scan(document)
        if here is not None and here.stat().st_size == size:
            return
        if shared.is_file() and shared.stat().st_size == size:
            self.db.set_personal_scan(document, shared)
        document.scan = name    # not arrived yet: taken the next time

    def _projects(self) -> None:
        for data in _dicts(self.state.get('projects')):
            uuid = _text(data.get('uuid'))
            title = _text(data.get('title')).strip()
            if not uuid or not title or uuid in self.hidden:
                continue
            updated = _text(data.get('updated_at'))
            meta = _text(data.get('meta_updated_at')) or updated
            observe_time(updated)
            deleted = self.db.deleted_at(uuid)
            if deleted and deleted >= updated:
                continue            # deleted here after their last change
            local = self.db.find_project_by_uuid(uuid)
            if local is None or _newer({**data, 'meta_updated_at': meta},
                                       self._project_data(local),
                                       'meta_updated_at'):
                self._save_project(local, data, title, updated, meta)
            else:
                self.projects[uuid] = local

    def _project_data(self, project: Project) -> dict:
        return {
            'uuid': project.uuid, 'title': project.title,
            'start_date': project.start_date, 'end_date': project.end_date,
            'summary': project.summary,
            'pitch_title': project.pitch_title,
            'meta_updated_at': project.meta_updated_at}

    def _save_project(self, local: Project | None, data: dict, title: str,
                      updated: str, meta: str) -> None:
        uuid = _text(data['uuid'])
        project = Project(
            id=local.id if local else None, title=title,
            start_date=_clean_date(data.get('start_date')),
            end_date=_clean_date(data.get('end_date')),
            summary=_text(data.get('summary')),
            root_dir=local.root_dir if local else '',
            naming_template=(_text(data.get('naming_template'))
                             or (local.naming_template if local
                                 else Project(None, '').naming_template)),
            cover_path=local.cover_path if local else '',
            uuid=uuid,
            updated_at=max(updated, local.updated_at if local else ''),
            places=_names(data.get('places')), tags=_names(data.get('tags')),
            photo_template=_text(data.get('photo_template')),
            video_template=_text(data.get('video_template')),
            audio_template=_text(data.get('audio_template')),
            meta_updated_at=meta,
            currency=_currency(data.get('currency')),
            exchange_rates=_rates(data.get('exchange_rates')),
            pitch_title=_text(data.get('pitch_title')))
        cover = _text(data.get('cover'))
        old_cover = project.cover_path
        if cover and len(cover) <= 6 and cover[1:].isalnum():
            source = self.dir / 'covers' / f'{uuid}{cover}'
            if source.is_file() and self.db.covers_dir is not None:
                target = self.db.new_cover_path(cover)
                shutil.copyfile(source, target)
                project.cover_path = str(target)
        elif not cover:
            project.cover_path = ''
        links = []
        for link in _dicts(data.get('people')):
            person = self.people.get(_text(link.get('person')))
            if person is not None:
                links.append((person, _text(link.get('role'))))
        self.db.save_project(project, touch=False, person_links=links)
        if old_cover and old_cover != project.cover_path:
            self.db.remove_cover(old_cover)
        self.projects[uuid] = project
        self.report.changed.add((uuid, 'project'))

    # records

    def _project(self, data: dict) -> Project | None:
        uuid = _text(data.get('project'))
        if uuid not in self.projects:
            local = self.db.find_project_by_uuid(uuid)
            if local is None:
                return None
            self.projects[uuid] = local
        return self.projects[uuid]

    def _folders(self, items: list[dict]) -> None:
        """Folders, parents first."""
        pending = list(items)
        for _round in range(64):
            if not pending:
                return
            left = []
            for data in pending:
                parent = data.get('parent')
                if parent and self.db.record_by_uuid(
                        Folder, 'folders', _text(parent)) is None and \
                        any(d.get('uuid') == parent for d in pending):
                    left.append(data)
                    continue
                self._record('folder', data)
            if len(left) == len(pending):
                return
            pending = left

    def _record(self, kind: str, data: dict) -> None:
        cls, table = RECORDS[kind]
        uuid = _text(data.get('uuid'))
        project = self._project(data)
        if not uuid or project is None:
            return
        updated = _text(data.get('updated_at'))
        observe_time(updated)
        deleted = self.db.deleted_at(uuid)
        if deleted and deleted >= updated:
            return
        local = self.db.record_by_uuid(cls, table, uuid)
        ours = None
        if local is not None:
            ours = _record_data(local, project.uuid, self._folder_uuids(
                project), self._person_uuids())
            if local.project_id != project.id or not _newer(
                    _shared(kind, data), _shared(kind, ours)):
                if kind == 'note':
                    self._agree(data, ours)
                return
        record = self._build(kind, data, project, local)
        if record is None:
            return
        if kind == 'media' and local is not None:
            # This computer's copy of the file, as its Carnet wrote it.
            for name in OWN_FIELDS:
                setattr(record, name, getattr(local, name))
        if kind == 'note' and ours is not None:
            self._keep_conflict(local, data, ours)
        save = {'agenda': self.db.save_agenda_item,
                'transaction': self.db.save_transaction,
                'note': self.db.save_note, 'folder': self.db.save_folder,
                'file': self.db.save_file, 'pin': self.db.save_pin,
                'transcript': self.db.save_transcript,
                'document': self.db.save_document,
                'sequence': self.db.save_sequence,
                'fact_check': self.db.save_fact_check,
                'faces': self.db.save_faces,
                'wall': self.db.save_wall,
                'sound': self.db.save_sound,
                'video': self.db.save_video,
                'rush': self.db.save_rush,
                'story': self.db.save_story}.get(kind)
        if kind == 'media':
            if local is None or any(
                    getattr(local, name) != getattr(record, name)
                    for name in WRITTEN_FIELDS):
                self.report.media_written.add(uuid)
            self.db.save_media(record, touch=False)
        else:
            save(record, touch=False)
        if kind == 'note':
            self._set_base(uuid, data)
        self.report.changed.add((project.uuid, kind))

    def _folder_uuids(self, project: Project) -> dict[int, str]:
        return {f.id: f.uuid for f in self.db.folders(project.id)}

    def _person_uuids(self) -> dict[int, str]:
        return {pid: uuid for uuid, pid in self.people.items()}

    def _folder_id(self, uuid) -> int | None:
        if not uuid:
            return None
        folder = self.db.record_by_uuid(Folder, 'folders', _text(uuid))
        return folder.id if folder else None

    def _build(self, kind: str, data: dict, project: Project, local):
        pid, uuid = project.id, _text(data['uuid'])
        updated = _text(data.get('updated_at'))
        record_id = local.id if local else None
        if kind == 'agenda':
            title = _text(data.get('title')).strip()
            if not title:
                return None
            return AgendaItem(
                record_id, pid, TASK if data.get('kind') == TASK else EVENT,
                title, _clean_date(data.get('day')),
                _time(data.get('start_time')), _time(data.get('end_time')),
                _text(data.get('location')), _text(data.get('details')),
                data.get('done') is True, uuid, updated)
        if kind == 'transaction':
            amount = _number(data.get('amount'), int, -1)
            currency = _text(data.get('currency')).upper()
            if amount < 0 or len(currency) != 3:
                return None
            return Transaction(
                record_id, pid,
                INCOME if data.get('kind') == INCOME else EXPENSE,
                _clean_date(data.get('day')),
                _text(data.get('category')) or 'other',
                _text(data.get('label')), amount, currency,
                _text(data.get('notes')), uuid, updated,
                _text(data.get('receipt')))
        if kind == 'note':
            return Note(
                record_id, pid, _clean_date(data.get('day')),
                _text(data.get('title')), _text(data.get('body')),
                _text(data.get('created_at')), updated, uuid,
                MARKDOWN if data.get('body_format') == MARKDOWN else PLAIN,
                _role(data, local))
        if kind == 'folder':
            name = _text(data.get('name')).strip()
            if not name:
                return None
            return Folder(record_id, pid, self._folder_id(data.get('parent')),
                          name, uuid, updated, _role(data, local))
        if kind == 'file':
            return self._build_file(data, project, local, updated)
        if kind == 'pin':
            lat = _number(data.get('latitude'), float, None)
            lon = _number(data.get('longitude'), float, None)
            if lat is None or lon is None or not (-90 <= lat <= 90
                                                  and -180 <= lon <= 180):
                return None
            return Pin(record_id, pid, lat, lon, _text(data.get('title')),
                       _text(data.get('notes')), uuid, updated,
                       _text(data.get('category'))[:40])
        if kind == 'document':
            return Document(record_id, pid, **_document_fields(data),
                            uuid=uuid, updated_at=updated)
        if kind == 'fact_check':
            state = _text(data.get('state'))
            return FactCheck(record_id, pid,
                             state if state in ('checked', 'wrong') else '',
                             _text(data.get('note'))[:2000], uuid, updated)
        if kind == 'sequence':
            sequence = Sequence(record_id, pid, _text(data.get('title')),
                                uuid=uuid, updated_at=updated)
            sequence.clips = _text(data.get('clips')) or '[]'
            sequence.set_parts(sequence.parts())    # only well formed
            return sequence
        if kind == 'wall':
            from . import wall
            return Wall(record_id, pid, _text(data.get('title')),
                        wall.dump(wall.parse(_text(data.get('content')))),
                        uuid, updated)
        if kind == 'story':
            from . import story
            return Story(record_id, pid, _text(data.get('title')),
                         story.dump(story.parse(_text(data.get('content')))),
                         uuid, updated)
        if kind == 'faces':
            media_uuid = _text(data.get('media_uuid'))
            if uuid != faces_uuid(media_uuid) or \
                    self.db.media_by_uuid(media_uuid) is None:
                return None     # the faces of a media removed here
            from . import faces
            return MediaFaces(record_id, pid, media_uuid,
                              faces.dump(faces.parse(_text(
                                  data.get('faces')))),
                              _text(data.get('model'))[:80], uuid, updated)
        if kind == 'sound':
            media_uuid = _text(data.get('media_uuid'))
            if uuid != sound_uuid(media_uuid) or \
                    self.db.media_by_uuid(media_uuid) is None:
                return None
            from . import sound_check
            state = _text(data.get('state'))
            return MediaSound(record_id, pid, media_uuid,
                              sound_check.dump(sound_check.parse(_text(
                                  data.get('content')))),
                              state if state in sound_check.STATES else '',
                              uuid, updated)
        if kind == 'video':
            media_uuid = _text(data.get('media_uuid'))
            if uuid != video_uuid(media_uuid) or \
                    self.db.media_by_uuid(media_uuid) is None:
                return None
            from . import video_check
            damage = _text(data.get('damage'))
            return MediaVideo(record_id, pid, media_uuid,
                              'fine' if data.get('state') == 'fine' else '',
                              damage if damage in video_check.DAMAGES
                              else '',
                              max(0.0, _number(data.get('stops'), float,
                                               0.0)), uuid, updated)
        if kind == 'rush':
            media_uuid = _text(data.get('media_uuid'))
            if uuid != rush_uuid(media_uuid) or \
                    self.db.media_by_uuid(media_uuid) is None:
                return None
            from . import rushes
            chosen = rushes.parse(_text(data.get('content')),
                                  _text(data.get('state')))
            return MediaRush(record_id, pid, media_uuid, chosen.state,
                             rushes.dump(chosen), uuid, updated)
        if kind == 'transcript':
            media_uuid = _text(data.get('media_uuid'))
            if uuid != transcript_uuid(media_uuid) or \
                    self.db.media_by_uuid(media_uuid) is None:
                return None
            said = Transcript(record_id, pid, media_uuid,
                              _text(data.get('language')),
                              _text(data.get('model')), uuid=uuid,
                              updated_at=updated)
            said.segments = _text(data.get('segments'))
            said.set_parts(said.parts())        # only well formed parts
            said.translation = _text(data.get('translation'))
            if said.translated() is None:
                said.translation = ''
            said.speakers = _text(data.get('speakers'))
            if said.speaker_labels() is None:
                said.speakers = ''
            return said
        return self._build_media(data, pid, record_id, updated,
                                 local)

    def _build_file(self, data: dict, project: Project, local,
                    updated: str) -> StoredFile | None:
        name = _text(data.get('name')).strip()
        size = _number(data.get('size'), int, -1)
        if not name or size < 0:
            return None
        uuid = _text(data['uuid'])
        if local is not None:
            stored_name = local.stored_name
        else:
            shared = self.dir / 'files' / uuid
            sources = [p for p in shared.iterdir() if p.is_file()
                       and not p.name.startswith('.')] \
                if shared.is_dir() else []
            if len(sources) != 1 or sources[0].stat().st_size != size:
                self.report.waiting += 1    # not arrived yet: next time
                return None
            stored_name = self.db.new_stored_name(project.uuid,
                                                  sources[0].name)
            shutil.copyfile(sources[0], self.db.stored_path(stored_name))
        return StoredFile(
            local.id if local else None, project.id,
            self._folder_id(data.get('folder')), name, stored_name,
            _text(data.get('original_name')), _text(data.get('mime')), size,
            _text(data.get('added_at')), uuid, _names(data.get('tags')),
            updated)

    def _build_media(self, data: dict, pid: int, record_id: int | None,
                     updated: str, local: Media | None = None
                     ) -> Media | None:
        rel_path = _text(data.get('rel_path')).strip()
        kind = data.get('kind')
        if not rel_path or kind not in MEDIA_KINDS or \
                rel_path.startswith('/') or '..' in rel_path.split('/'):
            return None
        latitude = _number(data.get('latitude'), float, None)
        longitude = _number(data.get('longitude'), float, None)
        if latitude is None or longitude is None:
            latitude = longitude = None
        return Media(
            record_id, pid, kind, rel_path,
            _text(data.get('original_name')) or Path(rel_path).name,
            max(0, _number(data.get('size'), int)),
            _text(data.get('source_key')), _text(data.get('checksum')),
            _text(data.get('captured_at')), _text(data.get('imported_at')),
            _text(data.get('camera')), _text(data.get('lens')),
            max(0, _number(data.get('width'), int)),
            max(0, _number(data.get('height'), int)),
            max(0.0, _number(data.get('duration'), float, 0.0)),
            latitude, longitude, _text(data.get('caption')),
            _text(data.get('place')), _text(data.get('category')),
            min(5, max(-1, _number(data.get('rating'), int))),
            _text(data['uuid']), _names(data.get('tags')),
            [self.people[p] for p in _names(data.get('people'))
             if p in self.people], updated,
            data.get('label') if data.get('label') in LABELS else '',
            # Unknown to an older Carnet: what it sends says nothing.
            data.get('position_source')
            if data.get('position_source') in POSITION_SOURCES else '',
            data.get('place_auto') is True, *_marks(data, local))

    # notes changed on both sides

    @staticmethod
    def _text_of(data: dict) -> str:
        return _digest([_text(data.get('title')), _text(data.get('body'))])

    def _set_base(self, uuid: str, data: dict) -> None:
        self.db.set_setting(f'base:{uuid}', self._text_of(data))

    def _agree(self, theirs: dict, ours: dict) -> None:
        """Same text on both sides: that is the version they share."""
        if self._text_of(theirs) == self._text_of(ours):
            self._set_base(_text(theirs.get('uuid')), ours)

    def _keep_conflict(self, local: Note, theirs: dict, ours: dict) -> None:
        """Their note replaces ours: keep ours as a copy if both changed
        since the version they last shared."""
        base = self.db.get_setting(f'base:{local.uuid}')
        mine, other = self._text_of(ours), self._text_of(theirs)
        if not base or mine == other or base in (mine, other):
            return
        title = local.title.strip() or _('Untitled note')
        copy = Note(None, local.project_id, local.day,
                    _('%(title)s (conflict, %(device)s)') % {
                        'title': title, 'device': self.own_name},
                    local.body, body_format=local.body_format)
        self.db.save_note(copy)
        self.report.conflicts += 1

    # deletions

    def _deletions(self) -> None:
        for data in _dicts(self.state.get('deletions')):
            uuid = _text(data.get('uuid'))
            kind = _text(data.get('kind'))
            when = _text(data.get('deleted_at'))
            if not uuid or not valid_stamp(when) or uuid in self.hidden \
                    or _text(data.get('project')) in self.hidden:
                continue
            observe_time(when)
            if self.db.deleted_at(uuid) >= when:
                continue
            if kind == 'project':
                local = self.db.find_project_by_uuid(uuid)
                if local is None or local.updated_at <= when:
                    if local is not None:
                        self.report.deleted_projects.add(uuid)
                        keep(self.db, local)    # a month in the trash
                    self.db.delete_project(local.id if local else -1, when)
                    if local is None:
                        self._bury(kind, uuid, uuid, when)
                continue
            if kind == 'person':
                into = _text(data.get('into'))
                into = into if valid_id(into) else ''
                local = self.db.person_id(uuid)
                target = self.db.person_id(into) if into else None
                if not into or target is None or into == uuid:
                    continue        # only merges travel, never a removal
                if local is not None:
                    self.db.merge_people(target, [local], when)
                    self.report.changed.add(('', 'people'))
                else:
                    self._bury(kind, uuid, '', when, into=into)
                continue
            if kind == 'personal_document':
                mine = {d.uuid: d for d in self.db.personal_documents()}
                local = mine.get(uuid)
                if local is None:
                    self._bury(kind, uuid, '', when)
                elif local.updated_at <= when:
                    self.db.delete_personal_document(local.id, when)
                    self.report.changed.add(('', 'personal_document'))
                continue
            if kind not in RECORDS:
                continue
            cls, table = RECORDS[kind]
            local = self.db.record_by_uuid(cls, table, uuid)
            project_uuid = _text(data.get('project'))
            if local is None:
                self._bury(kind, uuid, project_uuid, when,
                           _names(data.get('files'))[:20])
                continue
            if local.updated_at > when:
                continue            # changed here after it was deleted there
            delete = {'agenda': self.db.delete_agenda_item,
                      'transaction': self.db.delete_transaction,
                      'note': self.db.delete_note,
                      'folder': self.db.delete_folder,
                      'file': self.db.delete_file,
                      'pin': self.db.delete_pin,
                      'transcript': self.db.delete_transcript,
                      'document': self.db.delete_document,
                      'sequence': self.db.delete_sequence,
                      'fact_check': self.db.delete_fact_check,
                      'faces': self.db.delete_faces,
                      'wall': self.db.delete_wall,
                      'sound': self.db.delete_sound,
                      'video': self.db.delete_video,
                      'rush': self.db.delete_rush,
                      'story': self.db.delete_story}.get(kind)
            if kind == 'media':
                self.db.forget_media([local.id], when)
            else:
                delete(local.id, when)
            self.report.changed.add((project_uuid, kind))

    def _bury(self, kind: str, uuid: str, project_uuid: str,
              when: str, files: list[str] = (), into: str = '') -> None:
        with self.db.conn:
            self.db._bury(kind, uuid, project_uuid, when, files, into)


# -- all together -----------------------------------------------------------

def synchronize(db: Database, folder: str | Path | None = None,
                ) -> SyncReport:
    """Merge what the other machines wrote, then write this one's state.

    Raises SyncError if the shared folder cannot be used.
    """
    folder = check_folder(folder if folder is not None else sync_folder(db),
                          db)
    report = SyncReport()
    me = device_id(db)
    own_name = device_name(db)
    root = folder / DEVICES
    root.mkdir(exist_ok=True)
    for device_dir in sorted(root.iterdir()):
        if device_dir.name == me or not device_dir.is_dir():
            continue
        state = _read_state(device_dir)
        if state is None:
            continue
        report.errors.extend(f'{device_dir.name}: {what} ignored'
                             for what in state.pop('_dropped', []))
        written = _text(state.get('written_at'))
        observe_time(written)
        if written and db.get_setting(f'seen:{device_dir.name}') == written:
            continue                # nothing new from that machine
        waiting, errors = report.waiting, len(report.errors)
        _Merger(db, device_dir, state, report, own_name).run()
        # A record that could not be taken (a full disk…) is tried
        # again next time, even if that machine writes nothing new.
        if report.waiting == waiting and len(report.errors) == errors:
            db.set_setting(f'seen:{device_dir.name}', written)
    own = root / me
    own.mkdir(exist_ok=True)
    state, blobs, covers = build_state(db)
    state['device'] = {'id': me, 'name': own_name}
    try:
        _share_files(own, blobs, covers)
        _share_thumbnails(own, db, db.get_setting('sync_thumbnails') == '1')
        report.wrote = _write_state(own, state, db)
    except OSError as error:
        raise SyncError(str(error)) from error
    for note in state['records']['note']:
        # What this machine says is, from now on, the shared version
        # unless the others change it.
        if not db.get_setting(f'base:{note["uuid"]}'):
            db.set_setting(f'base:{note["uuid"]}', _Merger._text_of(note))
    report.devices = list_devices(folder, me)
    db.set_setting('last_sync', now_iso())
    return report
