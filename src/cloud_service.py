# cloud_service.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Sends the projects to their servers while Carnet is open (see `cloud`).

Each project may have a server (a setting of this computer:
`cloud:<project uuid>`). Carnet sends what is missing shortly after
starting, after an import, every ten minutes and when the network comes
back; never on a metered connection (a phone's hotspot, a satellite
link) unless allowed, and within the chosen speed. The daily check of
what the server holds sends nothing: it runs on a metered connection
too. Passphrases of the
encrypted servers are kept in GNOME's keyring. The database is only read
in the main thread; the worker thread gets files and paths.
"""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from gettext import gettext as _
from pathlib import Path

import gi

gi.require_version('Secret', '1')
from gi.repository import Gio, GLib, GObject, Secret  # noqa: E402

from . import cloud, disks, xmp  # noqa: E402
from .backup import export_backup  # noqa: E402
from .cloud import CloudError, Destination, Item, Manifest  # noqa: E402
from .cloud_sync import SYNC as _SYNC  # noqa: E402
from .db import (AUDIO, LABELS, PHOTO, VIDEO, Database,  # noqa: E402
                 Project, now_iso)
from .delivery import Selection  # noqa: E402
from .media import (TemplateError, base_directory, checksum,  # noqa: E402
                    default_kind_roots, effective_template,
                    follow_preferences, project_folder, project_slug,
                    render, unique_path)
from .dates import day_number  # noqa: E402
from .guards import UnsafePath, inside  # noqa: E402

_UUID = re.compile(r'[0-9a-f]{32}|[0-9a-f-]{36}')


def _sent_beside(top: Path, path: Path) -> bool:
    """Whether a file is in a media folder another computer sent beside
    Carnet/ in the mirror `top` (earlier versions)."""
    top = cloud.mirror_root(top).parent
    if top not in path.parents:
        return False
    return (top / path.relative_to(top).parts[0] / cloud.MARKER).is_file()


def _template_values(media, project, counter: int) -> dict:
    """What `render` needs, of a media already imported elsewhere."""
    try:
        captured = datetime.fromisoformat(media.captured_at)
    except ValueError:
        captured = datetime.now()
    stem, dot, extension = (media.original_name or
                            Path(media.rel_path).name).rpartition('.')
    if not dot:
        stem, extension = media.original_name, ''
    return {'captured': captured, 'name': stem,
            'ext': f'.{extension}' if extension else '',
            'camera': media.camera,
            'reportage_day': day_number(captured.date(), project.start_date),
            'project': project_slug(project.title), 'counter': counter}


def _move(source: Path, target: Path) -> None:
    """Move a file. To another disk: copied beside its target under a
    hidden name, written to the disk, then given its name, and only then
    the source removed: a stop never leaves half a file under its name."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(source, target)
        return
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
    partial = target.with_name(f'.{target.name}.part')
    shutil.copy2(source, partial)       # one left by a stop: replaced
    with open(partial, 'rb') as written:
        os.fsync(written.fileno())
    os.replace(partial, target)
    source.unlink()


# Why media another computer sent wait in the mirror, not placed.
NOT_KNOWN = 'not-known'         # their project or record not here yet
NO_FOLDER = 'no-folder'         # the folder of their kind is not there


def _forget_vanished(db, folder: Path, placed: dict[str, str],
                     by_uuid: dict, roots: dict[str, str]) -> bool:
    """A media placed here whose file is gone while the folder of its kind
    is there (its disk is here): removed by hand, it is forgotten from
    `placed` with its sidecars, so that the computer sending finds it
    missing and sends it again (placed anew). The folder of its kind not
    there: a disk unplugged, nothing changes. Whether any was forgotten."""
    forgotten = False
    for key, path in list(placed.items()):
        if ':' in key or key not in placed or Path(path).is_file():
            continue
        item = by_uuid.get(key)
        root = roots.get(item.kind) if item is not None else ''
        if not root or not Path(root).is_dir() or \
                Path(root) not in Path(path).parents:
            continue                # unplugged, or not this one's to say
        for other in [k for k in placed if k == key or
                      k.startswith(key + ':')]:
            placed.pop(other)
        db.forget_media_path(key, path)
        forgotten = True
    return forgotten


def _gone_there(folder: Path) -> set[str]:
    """The media the computer that sent a mirror's project no longer
    has (`cloud.GONE`): this one writes into the files it placed."""
    try:
        info = json.loads((folder / 'manifest').read_bytes())
    except (OSError, ValueError):
        return set()
    files = info.get('files') if isinstance(info, dict) else None
    if not isinstance(files, dict):
        return set()
    return {str(key).split(':')[0] for key, entry in files.items()
            if isinstance(entry, dict) and entry.get(cloud.GONE)}


def place_received(db, top: Path, project,
                   waiting: dict[str, int] | None = None) -> list[str]:
    """Put the media another computer sent into the mirror `top` (a folder
    of this computer) where this computer's own rules put them: its
    folders of each kind, its naming templates. Written down beside the
    manifest (`cloud.PLACED`), so that the computer sending still checks
    them, there. Returns the paths placed; those left waiting are counted
    in `waiting` by reason. The folder of a kind that is not there (a
    disk unplugged) is never made: its media wait."""
    waiting = {} if waiting is None else waiting
    folder = cloud.mirror_root(top) / project.uuid
    try:
        info = json.loads((folder / 'manifest').read_bytes())
    except (OSError, ValueError):
        return []
    files = info.get('files') if isinstance(info, dict) else None
    if not isinstance(files, dict):
        return []
    placed = cloud.read_placed_here(folder)
    received = cloud.local_media_folder(top, project.uuid)
    # Where the Preferences say, as for a project made here (never the
    # folder of the media itself when it is not there).
    own = project_folder(db, project)
    if own != db.media_root(project.uuid):
        try:
            Path(own).mkdir(exist_ok=True)
        except OSError:
            if not all(default_kind_roots(db).values()):
                return []
    follow_preferences(db, project)
    roots = db.kind_roots(project.uuid)
    media = db.media(project.id)
    by_uuid = {m.uuid: m for m in media}
    counters: dict[str, int] = {}
    numbers = {}
    for item in media:
        counters[item.kind] = counters.get(item.kind, 0) + 1
        numbers[item.uuid] = counters[item.kind]
    if _forget_vanished(db, folder, placed, by_uuid, roots):
        cloud.write_placed_here(folder, placed)
    # Placed before a stop (or a failure) that kept this computer from
    # noting where: noted now.
    known = db.media_paths(media)
    lost = {key: path for key, path in placed.items()
            if key in by_uuid and known.get(key) != path
            and Path(path).is_file()}
    if lost:
        db.set_media_paths(lost)
    taken: set[str] = set()
    done, paths = [], {}
    for key, entry in files.items():
        relative = str(entry.get('path') or '') \
            if isinstance(entry, dict) else ''
        item = by_uuid.get(key)
        if item is None or not relative.startswith('media/'):
            if item is None and ':' not in key and \
                    relative.startswith('media/') and \
                    (received / relative[len('media/'):]).is_file():
                waiting[NOT_KNOWN] = waiting.get(NOT_KNOWN, 0) + 1
            continue                # a sidecar, or not synchronised yet
        try:
            source = inside(received, relative[len('media/'):])
        except UnsafePath:
            continue
        if key in placed and Path(placed[key]).is_file():
            # Placed before: a sidecar made since joins it there.
            if _place_sidecars(files, key, received, source.name,
                               Path(placed[key]), placed):
                cloud.write_placed_here(folder, placed)
            _drop_leftover(source, Path(placed[key]))
            continue
        if not source.is_file():
            continue
        root = roots.get(item.kind)
        if not root or not Path(root).is_dir():
            waiting[NO_FOLDER] = waiting.get(NO_FOLDER, 0) + 1
            continue
        try:
            wanted = render(effective_template(db, project, item.kind),
                            _template_values(item, project,
                                             numbers[item.uuid]))
        except TemplateError:
            wanted = item.rel_path
        target = Path(root) / unique_path(Path(root), wanted, taken)
        taken.add(str(target.relative_to(root)))
        # Where it goes is written first: a stop half way never leaves
        # a file placed that nobody knows of (placed again, else).
        placed[key] = str(target)
        cloud.write_placed_here(folder, placed)
        _move(source, target)
        paths[key] = str(target)
        done.append(str(target))
        _place_sidecars(files, key, received, source.name, target, placed)
        cloud.write_placed_here(folder, placed)
        db.set_media_paths({key: str(target)})
    return done


def _drop_leftover(source: Path, placed: Path) -> None:
    """A file still in the mirror though placed (a stop between the copy
    to another disk and the removal): removed once it is the same."""
    try:
        if not source.is_file() or \
                source.stat().st_size != placed.stat().st_size or \
                checksum(source) != checksum(placed):
            return
        source.unlink()
    except OSError:
        pass


def _place_sidecars(files: dict, key: str, received: Path, name: str,
                    target: Path, placed: dict[str, str]) -> bool:
    """Move the sidecars received of the media `key` (its file `name`
    when sent) beside `target`, where it was placed; those placed already
    stay (a new version is sent straight there). Whether any moved."""
    moved = False
    for other, sidecar in files.items():
        if not other.startswith(key + ':') or other in placed or \
                not isinstance(sidecar, dict):
            continue
        try:
            origin = inside(received, str(sidecar.get(
                'path') or '')[len('media/'):])
        except UnsafePath:
            continue
        if not origin.is_file():
            continue
        beside = target.with_name(target.name + '.xmp') \
            if other.split(':', 1)[1] == name + '.xmp' \
            else target.with_suffix('.xmp')
        if beside.is_file():
            # One made here meanwhile (darktable…): both kept in it.
            try:
                before = beside.stat().st_mtime_ns
                xmp.replace_text(beside, xmp.merge_sidecar_text(
                    origin.read_text('utf-8'),
                    beside.read_text('utf-8')), before)
                origin.unlink()
            except (OSError, SyntaxError, UnicodeDecodeError):
                continue            # left waiting, nothing replaced
        else:
            _move(origin, beside)
        placed[other] = str(beside)
        moved = True
    return moved


def _count_unknown(top: Path, known: set[str],
                   waiting: dict[str, int]) -> None:
    """Count the media waiting in a mirror for a project this computer
    does not have (yet)."""
    root = cloud.mirror_root(top)
    for entry in _mirror_entries(root):
        if entry.name in known or not _UUID.fullmatch(entry.name):
            continue
        try:
            info = json.loads((entry / 'manifest').read_bytes())
        except (OSError, ValueError):
            continue
        files = info.get('files') if isinstance(info, dict) else None
        received = cloud.local_media_folder(top, entry.name)
        for key, item in (files.items() if isinstance(files, dict) else ()):
            relative = str(item.get('path') or '') \
                if isinstance(item, dict) else ''
            if ':' not in key and relative.startswith('media/') and \
                    (received / relative[len('media/'):]).is_file():
                waiting[NOT_KNOWN] = waiting.get(NOT_KNOWN, 0) + 1


# -- the mirror of this computer, hidden in its folder of media ---------

def own_mirror(db) -> Path:
    """Where another computer reaching this one over SSH sends its
    mirror: hidden at the top of the folder of the media (Preferences >
    General), on the disk of the media; what it receives is placed in
    this computer's folders from there (`place_received`)."""
    return Path(base_directory(db)) / cloud.MIRROR


def own_sync(db) -> Path | None:
    """Where the synchronisation of that mirror is: in Carnet's own
    folder, beside the database (`<it>/sync`), there even when the disk
    of the media is unplugged."""
    if getattr(db, 'path', None) is None:
        return None
    return Path(db.path).parent


def _mirror_entries(root: Path) -> list[Path]:
    """What a computer sent into the projects' folder of a mirror: a
    folder for each project, and that of the synchronisation (a project
    of this computer titled "Carnet" may have its own folders there)."""
    try:
        return [entry for entry in root.iterdir() if entry.is_dir() and (
            _UUID.fullmatch(entry.name) or entry.name == _SYNC)]
    except OSError:
        return []


def former_mirrors(db) -> list[Path]:
    """Where earlier versions, or this one before the folder of the media
    changed, kept the mirror, while something is still there: Carnet/ in
    the folder of the media, `mirror` beside the database, the hidden
    mirror of the former folder of the media."""
    own = own_mirror(db)
    found = [Path(base_directory(db))]
    if own_sync(db) is not None:
        found.append(own_sync(db) / 'mirror')
    previous = db.get_setting('mirror_at')
    if previous:
        found.append(Path(previous))
    return [top for top in dict.fromkeys(found) if top != own
            and _mirror_entries(cloud.mirror_root(top))]


def own_mirrors(db) -> list[Path]:
    """The former mirrors first (told to the others until they are
    moved, see `move_former_mirror`), then this computer's."""
    return former_mirrors(db) + [own_mirror(db)]


def _merge(source: Path, target: Path) -> None:
    """Move `source` into `target`; of two files, the one written last
    wins."""
    if source.is_dir() and not source.is_symlink():
        if not target.exists():
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source, target)      # the same disk: at once
                return
            except OSError as error:
                if error.errno != errno.EXDEV:
                    raise
            target.mkdir()
        if not target.is_dir():
            shutil.rmtree(source)
            return
        for child in list(source.iterdir()):
            _merge(child, target / child.name)
        source.rmdir()
    elif target.exists() and \
            target.stat().st_mtime_ns >= source.stat().st_mtime_ns:
        source.unlink()
    else:
        _move(source, target)


def make_own_mirror(db) -> bool:
    """Make the hidden mirror, only where the folder of the media is (a
    disk unplugged: nothing is made, see `cloud.require_mirror`); the
    folder of the media itself only when it is the default one, in the
    Pictures folder. Whether the mirror is there."""
    own = own_mirror(db)
    base = own.parent
    try:
        if not base.is_dir() and not db.get_setting('default_media_base'):
            base.mkdir(parents=True, exist_ok=True)
        if base.is_dir():
            own.mkdir(exist_ok=True)
    except OSError:
        pass
    return own.is_dir()


def move_former_mirror(db) -> bool:
    """Move what is in the former mirrors (`former_mirrors`) into the
    hidden one, the synchronisation beside the database, once their
    media are placed: the other computers follow (`cloud.follow_mirror`),
    nothing is sent again. The settings of this computer that named them
    follow too. Whether anything was moved."""
    formers = former_mirrors(db)
    if not formers or not make_own_mirror(db) or own_sync(db) is None:
        return False
    new, sync = own_mirror(db), own_sync(db)
    for former in formers:
        root = cloud.mirror_root(former)
        try:
            for entry in _mirror_entries(root):
                target = sync / _SYNC if entry.name == _SYNC \
                    else new / entry.name
                _merge(entry, target)
                db.moved_folder(str(entry), str(target))
            if root != former and not any(root.iterdir()):
                root.rmdir()
            if former.name in (cloud.MIRROR, 'mirror') and \
                    not any(former.iterdir()):
                former.rmdir()
        except OSError as error:
            print(f'carnet: moving the mirror failed: {error}',
                  file=sys.stderr)
            return False
        destinations = cloud.load_destinations(db)
        for destination in destinations:
            if destination.uri.rstrip('/') == former.as_uri():
                destination.uri = new.as_uri()
                destination.sync = str(sync)
            key = f'cloud_local:{destination.id}'
            if db.get_setting(key) == str(former):
                db.set_setting(key, str(new))
        cloud.save_destinations(db, destinations)
    db.set_setting('mirror_at', str(new))
    return True


def disk_moved(db, old: str, new: str) -> None:
    """A disk of this computer is mounted at `new`, no longer at `old`:
    what the mirrors note of the media placed on it follows."""
    old, new = old.rstrip('/'), new.rstrip('/')
    for top in own_mirrors(db):
        for entry in _mirror_entries(cloud.mirror_root(top)):
            placed = cloud.read_placed_here(entry)
            moved = {key: new + path[len(old):]
                     if path.startswith(old + '/') else path
                     for key, path in placed.items()}
            if moved != placed:
                try:
                    cloud.write_placed_here(entry, moved)
                except OSError as error:
                    print(f'carnet: {entry}: {error}', file=sys.stderr)


CHECK_SECONDS = 10 * 60
PLACE_SECONDS = 60             # media received, placed
VERIFY_EVERY_HOURS = 24         # what the server holds, looked at again
SPEED_SAMPLE = 4_000_000       # bytes sent before a speed is believed
FIRST_DELAY_SECONDS = 20
RETRY_SECONDS = 30              # after a connection lost, once
TELL_MS = 1000                  # between two counts during a sending
SCHEMA = Secret.Schema.new(
    'io.github.erwanbr.Carnet.Cloud', Secret.SchemaFlags.NONE,
    {'destination': Secret.SchemaAttributeType.STRING})
LIMITS = (0, 100_000, 300_000, 1_000_000, 3_000_000, 10_000_000)
PHOTOS = ('all', 'chosen', 'none')


@dataclass
class Summary:
    """A project on this computer and on its server (files, bytes)."""

    local_files: int
    local_bytes: int
    sent_files: int
    sent_bytes: int
    failed: int = 0
    # The files not there: key -> (signature, bytes).
    waiting: dict[str, tuple[str, int]] = field(default_factory=dict)
    # Of these, those the server has as they were before they changed
    # here (metadata written into the photos…): out of date, not absent.
    older: frozenset[str] = frozenset()
    # Of these, those on a disk that is unplugged: key -> its name. They
    # are still to send, once it is back.
    away: dict[str, str] = field(default_factory=dict)

    @property
    def can_send(self) -> bool:
        """Is there anything to send now?"""
        return self.todo_files > len(self.away)

    @property
    def todo_files(self) -> int:
        return self.local_files - self.sent_files

    @property
    def todo_bytes(self) -> int:
        return max(0, self.local_bytes - self.sent_bytes)

    @property
    def fraction(self) -> float:
        if not self.local_bytes:
            return 1.0 if not self.todo_files else 0.0
        return self.sent_bytes / self.local_bytes


@dataclass
class Received:
    """What another computer sent of a project into the mirror of this
    one: the keys of its files, their bytes, when it last did."""

    keys: set[str]
    bytes: int
    at: str


@dataclass
class ProjectCloud:
    """How a project is sent (a setting of this computer)."""

    destination: str = ''       # Destination.id, '' for none
    auto: bool = True
    photos: str = 'all'         # PHOTOS
    videos: bool = True
    sounds: bool = True


def store_passphrase(destination: Destination, passphrase: str) -> None:
    Secret.password_store_sync(
        SCHEMA, {'destination': destination.id}, Secret.COLLECTION_DEFAULT,
        f'Carnet: {destination.name}', passphrase, None)


def lookup_passphrase(destination: Destination) -> str:
    try:
        return Secret.password_lookup_sync(
            SCHEMA, {'destination': destination.id}, None) or ''
    except GLib.Error:
        return ''


def forget_passphrase(destination: Destination) -> None:
    try:
        Secret.password_clear_sync(SCHEMA, {'destination': destination.id},
                                   None)
    except GLib.Error:
        pass


class CloudService(GObject.Object):
    """Signals `changed` (a project's state moved: its uuid),
    `copies-changed` (its server holds other files than before, see
    `on_server`: its uuid; once a second at most during a sending) and
    `placing-changed` (the media received waiting to be placed, `waiting`,
    are no longer the same, some were placed, or the mirror moved)."""

    __gtype_name__ = 'CarnetCloudService'
    __gsignals__ = {
        'changed': (GObject.SignalFlags.RUN_LAST, None, (str,)),
        'copies-changed': (GObject.SignalFlags.RUN_LAST, None, (str,)),
        'placing-changed': (GObject.SignalFlags.RUN_LAST, None, ()),
    }

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.running: str = ''          # uuid of the project being sent
        self.progress = (0, 0)          # bytes sent, bytes to send
        # What the sending under way found or put on its server (the
        # state is only written at its end), and that server's id.
        self._arrived: set[str] = set()
        self._arrived_at = ''
        self._sending: dict[str, str] = {}      # key -> signature
        self._telling = 0
        self._stop: threading.Event | None = None
        self._cancellable: Gio.Cancellable | None = None
        self._again: set[str] = set()
        # The projects already tried in this round (since the last
        # tick): one whose server fails is not tried again before the
        # next, and never keeps the others from being sent.
        self._tried: set[str] = set()
        self._delay = 0
        self._placing = False
        self._placed: set[str] | None = None
        # Media another computer sent that wait in the mirror, by reason
        # (`NOT_KNOWN`, `NO_FOLDER`), as found by the last placing.
        self.waiting: dict[str, int] = {}
        monitor = Gio.NetworkMonitor.get_default()
        monitor.connect('network-changed', self._on_network)
        self._retry = 0
        self._retried = False       # since something last went well
        self._watch_sleep()

    @property
    def db(self):
        return self.app.db

    # -- settings ---------------------------------------------------------

    def destinations(self) -> list[Destination]:
        return cloud.load_destinations(self.db)

    def destination(self, uid: str) -> Destination | None:
        return next((d for d in self.destinations() if d.id == uid), None)

    def settings(self, project: Project) -> ProjectCloud:
        try:
            data = json.loads(self.db.get_setting(f'cloud:{project.uuid}',
                                                  '{}'))
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        destination = data.get('destination')
        if destination is None or (destination and
                                   self.destination(destination) is None):
            # Never chosen for this project, or that server was removed.
            destination = self.default_destination()
        found = ProjectCloud(
            str(destination or ''), bool(data.get('auto', True)),
            data.get('photos') if data.get('photos') in PHOTOS else 'all',
            bool(data.get('videos', True)), bool(data.get('sounds', True)))
        return found

    def default_destination(self) -> str:
        """The server every project uses unless told otherwise: the mirror
        the computers synchronise through, so that the media imported here
        reach the other computer with nothing to do; none on the computer
        that has that mirror itself."""
        uid = self.db.get_setting('sync_destination')
        destination = self.destination(uid) if uid else None
        if destination is None or destination.encrypt or \
                self.mirror_folder(destination) or self.is_here(destination):
            return ''
        return destination.id

    def is_here(self, destination: Destination) -> bool:
        """Whether a server is the folder of the media of this computer,
        where another computer sends its mirror (`base_mirror`)."""
        file = Gio.File.new_for_uri(destination.uri)
        return file.get_path() is not None and \
            Path(file.get_path()) in own_mirrors(self.db)

    def set_settings(self, project: Project, settings: ProjectCloud) -> None:
        self.db.set_setting(f'cloud:{project.uuid}', json.dumps(
            settings.__dict__))
        self.soon()

    @property
    def limit(self) -> int:
        value = self.db.get_setting('cloud_limit', '0')
        return int(value) if value.isdigit() else 0

    @property
    def metered_allowed(self) -> bool:
        return self.db.get_setting('cloud_metered', '0') == '1'

    def state(self, project: Project) -> dict:
        """{'destination': server id, 'sent': {key: signature},
        'failed': {key: error}, 'error': '', 'at': ISO time} of a
        project on this computer, towards its server: what was sent to another
        one counts for nothing (all of it goes to a new server)."""
        try:
            data = json.loads(self.db.get_setting(
                f'cloud_state:{project.uuid}', '{}'))
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        current = self.settings(project).destination
        owner = data.get('destination')
        if owner is None:           # written before servers were noted
            data['destination'] = current
        elif owner != current:
            return {'destination': current}
        return data

    def on_server(self, project: Project) -> set[str]:
        """The keys of the files of a project its server holds, those
        the sending under way just put there included."""
        state = self.state(project)
        held = set(state.get('sent') or {})
        if self.running == project.uuid and \
                self._arrived_at == state['destination']:
            held |= self._arrived
        return held

    def received(self, project: Project) -> Received | None:
        """What another computer sent of a project here, when this one is
        the mirror; None if nothing (or its manifest cannot be read).
        Only this computer's own mirror: a disk where it copies its
        projects itself is another matter (`mirror_folder`)."""
        for top in own_mirrors(self.db):
            manifest = cloud.mirror_root(top) / project.uuid / 'manifest'
            try:
                files = json.loads(manifest.read_bytes())['files']
                written = manifest.stat().st_mtime
                sizes = {key: entry.get('size') for key, entry
                         in files.items() if not entry.get(cloud.GONE)}
            except (OSError, ValueError, KeyError, TypeError,
                    AttributeError):
                continue
            if files:
                return Received(
                    set(sizes),
                    sum(s for s in sizes.values() if isinstance(s, int)),
                    datetime.fromtimestamp(written, timezone.utc)
                    .isoformat())
        return None

    # -- what to send -----------------------------------------------------

    def items(self, project: Project, settings: ProjectCloud,
              backup: Path | None, away: bool = False) -> list[Item]:
        """The files of a project to have on its server. `away`: those on
        a disk that is unplugged too, as they were last sent (to count
        them: they cannot be sent)."""
        db = self.db
        found = []
        known = disks.known_disks(db) if away else []
        noted: dict[str, list[str]] = {}    # media -> its keys sent
        sent = (self.state(project).get('sent') or {}) if away else {}
        for key in sent:
            noted.setdefault(key.split(':')[0], []).append(key)
        if backup is not None:
            found.append(Item('project', backup, 'project.zip', 'project',
                              backup.stat().st_size, project.updated_at))
        media = db.media(project.id)
        root = db.kind_roots(project.uuid)
        paths = db.media_paths(media)
        # Media already in the mirror (on the computer that has it) are
        # never sent onto themselves.
        destination = self.destination(settings.destination)
        local = self.mirror_folder(destination) if destination and \
            not destination.encrypt else ''
        mirror = cloud.mirror_root(Path(local)).resolve() if local else None
        stars = db.get_setting(f'deliver_stars:{project.uuid}', '3')
        label = db.get_setting(f'deliver_label:{project.uuid}', '0')
        chosen = Selection(
            int(stars) if stars.isdigit() else 3,
            (LABELS[int(label) - 1],) if label.isdigit() and
            0 < int(label) <= len(LABELS) else ())
        for item in media:
            if item.kind == PHOTO:
                if settings.photos == 'none' or (
                        settings.photos == 'chosen'
                        and not item.is_note    # its names are needed
                        and not chosen.wants(item)):
                    continue
                kind = 'chosen' if chosen.wants(item) else 'photo'
            elif item.kind == VIDEO:
                if not settings.videos:
                    continue
                kind = 'video'
            elif item.kind == AUDIO:
                if not settings.sounds:
                    continue
                kind = 'audio'
            else:
                continue
            path = db.locate(item, root, paths)
            if path is None:
                continue
            gone_with = ''
            if not path.is_file():
                gone_with = disks.away(known, path) if away else ''
                if not gone_with:
                    continue
            if mirror is not None and (
                    mirror in path.resolve().parents
                    or _sent_beside(Path(local).resolve(), path.resolve())):
                continue
            relative = f'media/{item.rel_path}'
            if gone_with:
                for key in {item.uuid, *noted.get(item.uuid, ())}:
                    signature = str(sent.get(key) or '')
                    size = signature.partition(':')[0]
                    name = key.partition(':')[2]
                    found.append(Item(
                        key, path.with_name(name) if name else path,
                        str(Path(relative).parent / name) if name
                        else relative, 'sidecar' if name else kind,
                        int(size) if size.isdigit() else item.size,
                        signature, gone_with))
                continue
            found.append(Item(item.uuid, path, relative, kind,
                              path.stat().st_size, cloud.signature_of(path)))
            for sidecar in xmp.sidecar_paths(path):
                if sidecar.is_file():
                    found.append(Item(
                        f'{item.uuid}:{sidecar.name}', sidecar,
                        str(Path(relative).parent / sidecar.name),
                        'sidecar', sidecar.stat().st_size,
                        cloud.signature_of(sidecar)))
        return found

    def summary(self, project: Project) -> Summary:
        """What a project has here, and how much of it the server has."""
        # The project of a window is the one it was opened with: what
        # was changed in it since moved its time in the database only.
        project = self.db.get_project(project.id) or project
        settings = self.settings(project)
        state = self.state(project)
        sent = state.get('sent') or {}
        items = self.items(project, settings, None, away=True)
        size = state.get('project_size')
        items.append(Item('project', Path(), 'project.zip', 'project',
                          size if isinstance(size, int) else 0,
                          project.updated_at))
        done = [i for i in items
                if cloud.same_signature(sent.get(i.key), i.signature)]
        waiting = {i.key: (i.signature, i.size) for i in items
                   if not cloud.same_signature(sent.get(i.key),
                                               i.signature)}
        return Summary(len(items), sum(i.size for i in items),
                       len(done), sum(i.size for i in done),
                       len(state.get('failed') or {}), waiting,
                       frozenset(waiting.keys() & sent.keys()),
                       {i.key: i.away for i in items
                        if i.away and i.key in waiting})

    def project_stuck(self, project: Project) -> str:
        """Why the file of a project will not reach its server by itself
        ('' if it will, at a next round): not sent automatically, or the
        last sending or daily check failed."""
        state = self.state(project)
        failed = state.get('failed') or {}
        # Under way again: what the last time said is no longer so.
        why = '' if self.running == project.uuid else (
            state.get('error') or failed.get('project') or
            state.get('verify_error'))
        if why:
            return str(why)
        if not self.settings(project).auto:
            return _('Automatic sending is off for this project.')
        return ''

    def followed(self, project: Project, summary: Summary) -> Summary:
        """`summary` with what the sending under way put on the server
        since: no file is read again."""
        if self.running != project.uuid or \
                self._arrived_at != self.settings(project).destination:
            return summary
        came = {key: size for key, (signature, size)
                in summary.waiting.items() if key in self._arrived and
                cloud.same_signature(self._sending.get(key), signature)}
        return replace(summary, sent_files=summary.sent_files + len(came),
                       sent_bytes=summary.sent_bytes + sum(came.values()),
                       older=summary.older - came.keys())

    # -- running ----------------------------------------------------------

    # -- mirrors seen from another computer -----------------------------

    def mirror_folder(self, destination: Destination) -> str:
        """Where a mirror's folder is on this computer ('' if unknown)."""
        return self.db.get_setting(f'cloud_local:{destination.id}')

    def in_mirror(self, path: str | Path) -> bool:
        """Whether a file or folder is in a mirror's folder on this
        computer: filled by Carnet from another computer."""
        if not path:
            return False
        path = Path(path)
        if str(path) in self.placed_paths():
            return True             # placed here, the other computer's
        for destination in self.destinations():
            folder = self.mirror_folder(destination)
            if folder and (path == Path(folder)
                           or Path(folder) in path.parents):
                return True
        if own_mirror(self.db) in path.parents:
            return True
        for top in former_mirrors(self.db):     # not moved yet
            root = cloud.mirror_root(top)
            if root in path.parents and _UUID.fullmatch(
                    path.relative_to(root).parts[0]):
                return True
        # The former mirror, in the folder of the media, holds only
        # Carnet/<project uuid>/: a project titled "Carnet" may have its
        # own folder named so there.
        base = Path(base_directory(self.db))
        implicit = base / cloud.ROOT
        if implicit in path.parents:
            return _UUID.fullmatch(path.relative_to(implicit).parts[0]) \
                is not None
        # Beside it, the media another computer sent in a folder of their
        # own, marked as the project's (earlier versions).
        if base in path.parents:
            first = path.relative_to(base).parts[0]
            return (base / first / cloud.MARKER).is_file()
        return False

    def own_files(self, uuids: set[str]) -> set[str]:
        """The media whose file is not in a mirror: another computer
        sends its own files there, already written; this one never
        writes into them what the synchronisation brought."""
        kept = set()
        for uuid in uuids:
            media = self.db.media_by_uuid(uuid)
            project = self.db.get_project(media.project_id) \
                if media is not None else None
            if project is None:
                continue
            path = self.db.locate(media, self.db.kind_roots(project.uuid),
                                  self.db.media_paths([media]))
            if path is not None and not self.in_mirror(path):
                kept.add(uuid)
        return kept

    def gone_files(self, project: Project) -> set[str]:
        """The media of a project whose file this computer no longer has.
        Not those on a disk that is unplugged: they are still this
        computer's, which writes into them once the disk is back."""
        media = self.db.media(project.id)
        roots = self.db.kind_roots(project.uuid)
        paths = self.db.media_paths(media)
        gone = set()
        for item in media:
            path = self.db.locate(item, roots, paths)
            if path is None or not (path.is_file() or
                                    disks.offline(self.db, path)):
                gone.add(item.uuid)
        return gone

    def others_files(self, uuids: set[str]) -> set[str]:
        """Those media whose file here is in a mirror: another
        computer's, which it writes and sends (see `own_files`)."""
        found = set()
        for uuid in uuids:
            media = self.db.media_by_uuid(uuid)
            project = self.db.get_project(media.project_id) \
                if media is not None else None
            if project is None:
                continue
            path = self.db.locate(media, self.db.kind_roots(project.uuid),
                                  self.db.media_paths([media]))
            if path is not None and self.in_mirror(path):
                found.add(uuid)
        return found

    def base_mirror(self) -> str:
        """The mirror of this computer when the person gave none, where
        another computer reaching this one over SSH sends its own
        (`own_mirror`; the former one while it is not moved)."""
        return str(own_mirrors(self.db)[0])

    def mirror_folders(self) -> list[str]:
        """The folders of this computer that hold mirrors: those the
        person gave, then `own_mirrors`."""
        found = []
        for destination in self.destinations():
            folder = self.mirror_folder(destination)
            if folder and not destination.encrypt and folder not in found:
                found.append(folder)
        for base in map(str, own_mirrors(self.db)):
            if base not in found:
                found.append(base)
        return found

    def tell_where(self) -> None:
        """Tell the other computers, beside the database, where the
        mirror is here (see `cloud.find_told`): the hidden one, made if
        the folder of the media is there, its synchronisation beside the
        database; a former one while it is not moved."""
        if getattr(self.db, 'path', None) is None:
            return
        if make_own_mirror(self.db) and not former_mirrors(self.db):
            self.db.set_setting('mirror_at', str(own_mirror(self.db)))
        mirror = self.mirror_folders()[0]
        cloud.write_whereabouts(
            self.db.path.parent, mirror,
            str(own_sync(self.db)) if mirror == str(own_mirror(self.db))
            else '')

    def set_mirror_folder(self, destination: Destination,
                          folder: str) -> int:
        self.db.set_setting(f'cloud_local:{destination.id}', folder)
        return self.link_mirrors()

    def link_mirrors(self) -> int:
        """Give the projects without media on this computer those of a
        mirror found here (another computer sent them). Returns how many
        projects were linked."""
        linked = 0
        self.tell_where()
        for local in self.mirror_folders():
            for project in self.db.list_projects():
                media = cloud.local_media_folder(Path(local), project.uuid)
                current = self.db.media_root(project.uuid)
                if not media.is_dir() or str(media) == current:
                    continue
                # Moved beside Carnet/ by the computer sending: followed.
                former = cloud.mirror_root(Path(local)) / project.uuid / \
                    'media'
                if current and Path(current).is_dir() and \
                        Path(current) != former:
                    continue        # this computer has its own
                self.db.set_media_root(project.uuid, str(media))
                linked += 1
        return linked

    def start(self) -> None:
        GLib.timeout_add_seconds(FIRST_DELAY_SECONDS, self._tick_once)
        self.link_mirrors()
        self.place_soon()
        GLib.timeout_add_seconds(CHECK_SECONDS, self._tick)
        GLib.timeout_add_seconds(PLACE_SECONDS, self._place_tick)

    # -- media received, placed as this computer places its own ---------

    def placed_paths(self) -> set[str]:
        """The files of this computer that another one sent and that were
        placed in its own folders (`place_received`)."""
        if self._placed is None:
            found = set()
            for local in self.mirror_folders():
                try:
                    folders = list(cloud.mirror_root(Path(local)).iterdir())
                except OSError:
                    continue
                for folder in folders:
                    gone = _gone_there(folder)
                    found.update(path for key, path in
                                 cloud.read_placed_here(folder).items()
                                 if key.split(':')[0] not in gone)
            self._placed = found
        return self._placed

    def _place_tick(self) -> bool:
        self.place_soon()
        return GLib.SOURCE_CONTINUE

    def place_soon(self) -> None:
        """Place what another computer sent here (in a worker thread with
        its own database connection: files may move between disks)."""
        if self._placing or getattr(self.db, 'path', None) is None:
            return
        self._placing = True
        path, folders = self.db.path, self.mirror_folders()

        def work() -> None:
            placed, moved, waiting = [], False, {}
            try:
                db = Database(path)
                try:
                    projects = db.list_projects()
                    for local in folders:
                        for project in projects:
                            placed += place_received(db, Path(local),
                                                     project, waiting)
                        _count_unknown(Path(local),
                                       {p.uuid for p in projects}, waiting)
                    # Placed from where they were first: then moved.
                    moved = move_former_mirror(db)
                finally:
                    db.close()
            except Exception as error:  # noqa: BLE001 - keep Carnet up
                print(f'carnet: placing received media failed: {error}',
                      file=sys.stderr)
            GLib.idle_add(self._placed_done, placed, moved, waiting)

        threading.Thread(target=work, daemon=True).start()

    def _placed_done(self, placed: list[str], moved: bool = False,
                     waiting: dict[str, int] | None = None) -> bool:
        self._placing = False
        self._placed = None
        waiting = {k: v for k, v in (waiting or {}).items() if v}
        changed = waiting != self.waiting
        self.waiting = waiting
        if moved:
            self.tell_where()       # the others follow it there
        # Only when something moved: a pass runs every minute.
        if changed or moved or placed:
            self.emit('placing-changed')
        return GLib.SOURCE_REMOVE

    def _tick_once(self) -> bool:
        self.run()
        return GLib.SOURCE_REMOVE

    def _tick(self) -> bool:
        self.run()
        return GLib.SOURCE_CONTINUE

    def _on_network(self, monitor, available: bool) -> None:
        if available:
            self._retried = False
            self.soon()

    def _watch_sleep(self) -> None:
        """Be told by the system when the computer wakes up."""
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        except GLib.Error:
            return                  # no such bus: only the retries
        bus.signal_subscribe(
            'org.freedesktop.login1', 'org.freedesktop.login1.Manager',
            'PrepareForSleep', '/org/freedesktop/login1', None,
            Gio.DBusSignalFlags.NONE, self._on_sleep)

    def _on_sleep(self, _bus, _sender, _path, _interface, _signal,
                  parameters) -> None:
        if not parameters.unpack()[0]:      # True: about to sleep
            self.woke()

    def woke(self) -> None:
        """The computer slept: its connections may be dead without
        anything saying so. Those that no longer answer are let go of (a
        sending stuck on one fails then, and is taken up again), then
        what waits is sent."""
        if self.db is None:
            return
        self._retried = False
        uris = {d.uri for d in self.destinations()
                if not d.uri.startswith('file:')}

        def work() -> None:
            for uri in uris:
                try:
                    cloud.still_mounted(Gio.File.new_for_uri(uri))
                except Exception as error:  # noqa: BLE001 - keep Carnet up
                    print(f'carnet: after a sleep: {error}',
                          file=sys.stderr)
            GLib.idle_add(self._woken)

        threading.Thread(target=work, daemon=True).start()

    def _woken(self) -> bool:
        self.soon()
        return GLib.SOURCE_REMOVE

    def _retry_soon(self) -> None:
        """A connection was lost: tried again in a moment, once; then at
        the next tick, as ever (a computer that is off)."""
        if self._retry or self._retried:
            return
        self._retried = True
        self._retry = GLib.timeout_add_seconds(RETRY_SECONDS,
                                               self._retry_now)

    def _retry_now(self) -> bool:
        if self.running:
            return GLib.SOURCE_CONTINUE     # once that one is over
        self._retry = 0
        self.run()
        return GLib.SOURCE_REMOVE

    def soon(self) -> None:
        """Something changed (an import…): send in a little while."""
        if self._delay:
            GLib.source_remove(self._delay)
        self._delay = GLib.timeout_add_seconds(5, self._delayed)

    def _delayed(self) -> bool:
        self._delay = 0
        self.run()
        return GLib.SOURCE_REMOVE

    def why_waiting(self) -> str:
        """Why nothing is sent now ('' if it can be)."""
        monitor = Gio.NetworkMonitor.get_default()
        if not monitor.get_network_available():
            return _('No network')
        if monitor.get_network_metered() and not self.metered_allowed:
            return _('Paused: the connection is metered')
        return ''

    @staticmethod
    def can_check() -> bool:
        """Can the server be looked at now (the network is there, metered
        or not)?"""
        return Gio.NetworkMonitor.get_default().get_network_available()

    def run(self, only: Project | None = None, force: bool = False) -> None:
        """Send every project set to be sent automatically (or `only`)."""
        if self.db is None:
            return
        if self.running:
            if only is not None:
                self._again.add(only.uuid)
            return
        self._tried = set()             # a new round
        self._round(only, force)

    def _round(self, only: Project | None = None,
               force: bool = False) -> None:
        """Send the next project of this round that needs it."""
        if self.db is None or self.running:
            return
        # On a metered connection only the sending waits: the daily
        # check lists the server's folders, it sends nothing.
        sending = force or not self.why_waiting()
        if not sending and not self.can_check():
            return
        projects = [only] if only else self.db.list_projects()
        for project in projects:
            if only is None and project.uuid in self._tried:
                continue
            settings = self.settings(project)
            if not settings.destination or not (settings.auto or only):
                continue
            self._tried.add(project.uuid)
            # Once a day, what the server holds is looked at (before
            # sending: what is missing then goes again).
            if self._verify_due(project) and self._verify(project,
                                                          settings):
                return
            if sending and self._send(project, settings):
                return              # one at a time; the next after it

    def stop(self) -> None:
        """Stop the sending or checking under way, even a stuck one."""
        if self._stop is not None:
            self._stop.set()
        if self._cancellable is not None:
            self._cancellable.cancel()

    def _begin(self, project: Project) -> threading.Event:
        """The sending or checking of `project` starts: what stops it."""
        self._stop = threading.Event()
        self._cancellable = Gio.Cancellable()
        self.running = project.uuid
        self._arrived = set()
        self._arrived_at = ''
        return self._stop

    def _end(self) -> bool:
        """The sending or checking is over; whether it was stopped."""
        stopped = self._stop is not None and self._stop.is_set()
        self.running = ''
        self._stop = None
        self._cancellable = None
        return stopped

    def _send(self, project: Project, settings: ProjectCloud) -> bool:
        destination = self.destination(settings.destination)
        if destination is None:
            return False
        # The time of the project now, not the one of the window that
        # asked ("Send now"): it may have been opened before a change.
        project = self.db.get_project(project.id)
        if project is None:
            return False
        state = self.state(project)
        sent = state.get('sent') or {}
        backup = None
        if sent.get('project') != project.updated_at:
            folder = self.db.path.parent if self.db.path else Path.home()
            backup = folder / f'.cloud-{project.uuid}.zip'
            try:
                self.app.flush_windows()
                # What was being typed is saved now: the project's time
                # with it, or the backup would go again next time.
                fresh = self.db.get_project(project.id)
                if fresh is None:
                    # Removed meanwhile (the synchronisation…): an empty
                    # backup must never replace the one on the server.
                    return False
                project = fresh
                export_backup(self.db, backup, [project.id])
            except OSError as error:
                self._record(project, {}, {}, str(error))
                return False
        items = self.items(project, settings, backup)
        writer = getattr(self.app, 'writer', None)
        if writer is not None and writer.unwritten:
            # Their metadata go into them first: sent once, as they are.
            items = [i for i in items
                     if i.key.split(':')[0] not in writer.unwritten]
        todo = [i for i in items
                if not cloud.same_signature(sent.get(i.key), i.signature)]
        # The media whose file is no longer here (a mirror only: there
        # the other computer writes their metadata from then on).
        gone = None if destination.encrypt else self.gone_files(project)
        if not todo and (gone is None or
                         gone == set(state.get('gone') or ())):
            if backup is not None:
                backup.unlink(missing_ok=True)  # made for nothing
            return False
        passphrase = lookup_passphrase(destination) \
            if destination.encrypt else ''
        if destination.encrypt and not passphrase:
            if backup is not None:
                backup.unlink(missing_ok=True)
            self._record(project, {}, {}, _(
                'The passphrase of this server is not in the keyring: '
                'set it again in the preferences.'))
            return False
        info = Manifest(project.uuid, project.title, project.updated_at,
                        Path(self.db.media_root(project.uuid) or '').name)
        stop = self._begin(project)
        cancellable = self._cancellable
        self._arrived_at = destination.id
        self._sending = {i.key: i.signature for i in items}
        total = sum(i.size for i in todo)
        self.progress = (0, total)
        task = self.app.activity.add(
            _('Sending %(project)s to %(server)s')
            % {'project': project.title, 'server': destination.name},
            self.stop)
        task.update(0.0, GLib.format_size(total))
        done = [0]
        limit = self.limit          # the database stays in this thread

        def moved(_key: str, count: int) -> None:
            done[0] += count
            GLib.idle_add(self._moved, task, done[0], total)

        listed: set[str] = set()    # by the server's manifest

        def arrived(keys: list[str], known: bool) -> None:
            if known:
                listed.update(keys)
            GLib.idle_add(self._arrive, keys)

        def work() -> None:
            report, error, lost = None, '', False
            try:
                self._follow(destination, cancellable)
                keys = cloud.open_keys(destination, passphrase, create=True)
                started = time.monotonic()
                report = cloud.send_project(destination, keys, info, items,
                                            stop, moved, limit, cancellable,
                                            gone, arrived)
                elapsed = time.monotonic() - started
                if done[0] >= SPEED_SAMPLE and elapsed > 0:
                    GLib.idle_add(self._speed, destination,
                                  done[0] / elapsed)
            except CloudError as failure:
                error = str(failure)
                lost = isinstance(failure, cloud.ConnectionLost)
            except Exception as failure:  # noqa: BLE001 - keep Carnet up
                error = f'{type(failure).__name__}: {failure}'
                print(f'carnet: sending failed: {error}', file=sys.stderr)
            GLib.idle_add(self._sent, project, task, items, report, error,
                          backup, destination.id, gone, listed, lost)

        threading.Thread(target=work, daemon=True).start()
        self.emit('changed', project.uuid)
        return True

    def _follow(self, destination: Destination, cancellable=None) -> None:
        """(In a worker thread.) The Carnet of the computer reached over
        SSH moved its mirror: followed, before anything is sent there or
        checked (`cloud.follow_mirror`); saved in the main thread."""
        try:
            if not cloud.follow_mirror(destination, cancellable):
                return
        except (CloudError, GLib.Error):
            return                  # what is done next says what fails
        GLib.idle_add(self._followed, destination.id, destination.uri,
                      destination.sync)

    def _followed(self, uid: str, uri: str, sync: str) -> bool:
        destinations = self.destinations()
        for known in destinations:
            if known.id == uid:
                known.uri, known.sync = uri, sync
        cloud.save_destinations(self.db, destinations)
        return GLib.SOURCE_REMOVE

    # -- checking what the server holds ----------------------------------

    def _verify_due(self, project: Project) -> bool:
        state = self.state(project)
        if not state.get('sent'):
            return False            # nothing sent yet: nothing to check
        last = state.get('verified_at')
        if not isinstance(last, str) or not last:
            return True
        try:
            then = datetime.fromisoformat(last.replace('Z', '+00:00'))
        except ValueError:
            return True
        return datetime.now(timezone.utc) - then > \
            timedelta(hours=VERIFY_EVERY_HOURS)

    def _verify(self, project: Project, settings: ProjectCloud) -> bool:
        """Is each file the server should hold there, at its size? (In
        a thread; nothing downloaded.)"""
        destination = self.destination(settings.destination)
        if destination is None:
            return False
        passphrase = lookup_passphrase(destination) \
            if destination.encrypt else ''
        if destination.encrypt and not passphrase:
            return False
        stop = self._begin(project)
        cancellable = self._cancellable
        task = self.app.activity.add(
            _('Checking %(project)s on %(server)s')
            % {'project': project.title, 'server': destination.name},
            self.stop)

        def work() -> None:
            report, error, lost = None, '', False
            try:
                self._follow(destination, cancellable)
                keys = cloud.open_keys(destination, passphrase,
                                       create=False)
                report = cloud.check_project(destination, keys,
                                             project.uuid, stop, cancellable)
            except CloudError as failure:
                error = str(failure)
                lost = isinstance(failure, cloud.ConnectionLost)
            except Exception as failure:  # noqa: BLE001 - keep Carnet up
                error = f'{type(failure).__name__}: {failure}'
                print(f'carnet: checking failed: {error}', file=sys.stderr)
            GLib.idle_add(self._verified, project, task, report, error,
                          destination.id, lost)

        threading.Thread(target=work, daemon=True).start()
        self.emit('changed', project.uuid)
        return True

    def _verified(self, project: Project, task,
                  report: cloud.Check | None, error: str,
                  destination: str, lost: bool = False) -> bool:
        task.finish()
        stopped = self._end()
        if lost and not stopped:
            self._retry_soon()
        state = self.state(project)
        if state['destination'] != destination:
            self.emit('changed', project.uuid)
            if not stopped:
                GLib.idle_add(self._next, set())
            return GLib.SOURCE_REMOVE   # another server meanwhile
        if report is not None:
            # What the server's manifest does not list (another
            # server, a manifest lost) is not there either.
            bad = set(report.bad)
            state['sent'] = {key: value for key, value in
                             (state.get('sent') or {}).items()
                             if key in report.listed and key not in bad}
            state['verified_at'] = now_iso()
            state['verified'] = {'checked': report.checked,
                                 'missing': len(report.missing),
                                 'wrong': len(report.wrong)}
            state.pop('verify_error', None)
            state.pop('verify_failed_at', None)
        elif not stopped:
            # Not concluded (no network…): told in the Cloud tab, tried
            # again at the next tick.
            state['verify_error'] = error
            state['verify_failed_at'] = now_iso()
        self.db.set_setting(f'cloud_state:{project.uuid}', json.dumps(state))
        self.emit('changed', project.uuid)
        self._copies_now(project)
        # Checked: now sent what is missing. Not concluded: this project
        # waits for the next round, the others go on.
        if not stopped:
            GLib.idle_add(self._next,
                          {project.uuid} if report is not None else set())
        return GLib.SOURCE_REMOVE

    def _speed(self, destination: Destination, speed: float) -> bool:
        """The speed seen towards a server, to tell how long the rest
        will take (see `end_of_day`)."""
        from .end_of_day import speed_key
        self.db.set_setting(speed_key(destination.id), str(int(speed)))
        return GLib.SOURCE_REMOVE

    def _moved(self, task, done: int, total: int) -> bool:
        self.progress = (done, total)
        task.update(done / total if total else -1,
                    _('%(done)s of %(total)s') % {
                        'done': GLib.format_size(done),
                        'total': GLib.format_size(total)})
        if self.running:
            self.emit('changed', self.running)
        return GLib.SOURCE_REMOVE

    def _arrive(self, keys: list[str]) -> bool:
        """Files are on the server: said once a second at most."""
        if self.running and not self._arrived.issuperset(keys):
            self._arrived.update(keys)
            if not self._telling:
                self._telling = GLib.timeout_add(TELL_MS, self._tell_copies,
                                                 self.running)
        return GLib.SOURCE_REMOVE

    def _tell_copies(self, uuid: str) -> bool:
        self._telling = 0
        self.emit('copies-changed', uuid)
        return GLib.SOURCE_REMOVE

    def _copies_now(self, project: Project) -> None:
        """The state was written: said at once."""
        if self._telling:
            GLib.source_remove(self._telling)
        self._tell_copies(project.uuid)

    def _record(self, project: Project, sent: dict, failed: dict,
                error: str, project_size: int | None = None,
                destination: str | None = None) -> None:
        state = self.state(project)
        if destination is not None and state['destination'] != destination:
            return      # its server was changed meanwhile: means nothing
        if project_size is not None:
            state['project_size'] = project_size
        state['sent'] = {**(state.get('sent') or {}), **sent}
        state['failed'] = failed
        state['error'] = error
        state['at'] = now_iso()
        self.db.set_setting(f'cloud_state:{project.uuid}', json.dumps(state))
        self.emit('changed', project.uuid)

    def _sent(self, project: Project, task, items: list[Item],
              report: cloud.Report | None, error: str,
              backup: Path | None, destination: str,
              gone: set[str] | None = None,
              listed: set[str] | None = None,
              lost: bool = False) -> bool:
        task.finish()
        stopped = self._end()
        if report is not None and report.lost:
            lost, error = True, error or report.lost
        if lost and not stopped:
            self._retry_soon()
        elif report is not None:
            self._retried = False
        signatures = {i.key: i.signature for i in items}
        sizes = {i.key: i.size for i in items}
        if report is not None and report.full and not error:
            error = _('The disk of that server is nearly full: the rest is '
                      'sent once there is room.')
        if report is not None:
            sent = {k: signatures[k] for k in report.sent + report.present
                    if k in signatures}
            self._record(project, sent, report.failed, error,
                         sizes['project'] if 'project' in sent else None,
                         destination)
        else:
            # Cut before its end: what the server's manifest lists by
            # then is there all the same.
            sent = {k: signatures[k] for k in listed or ()
                    if k in signatures}
            self._record(project, sent, {}, error,
                         sizes['project'] if 'project' in sent else None,
                         destination)
        self._copies_now(project)
        if report is not None and gone is not None:
            state = self.state(project)     # said there: not said again
            state['gone'] = sorted(gone)
            self.db.set_setting(f'cloud_state:{project.uuid}',
                                json.dumps(state))
        if backup is not None:
            backup.unlink(missing_ok=True)
        again = self._again
        self._again = set()
        if not stopped:
            # Even after a failure: the other projects are not held up
            # by this one (tried again at the next round).
            GLib.idle_add(self._next, again)
        return GLib.SOURCE_REMOVE

    def _next(self, again: set[str]) -> bool:
        for uuid in again:
            project = self.db.find_project_by_uuid(uuid)
            if project is not None:
                self._round(project)
                return GLib.SOURCE_REMOVE
        self._round()
        return GLib.SOURCE_REMOVE
