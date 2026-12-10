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
link) unless allowed, and within the chosen speed. Passphrases of the
encrypted servers are kept in GNOME's keyring. The database is only read
in the main thread; the worker thread gets files and paths.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from gettext import gettext as _
from pathlib import Path

import gi

gi.require_version('Secret', '1')
from gi.repository import Gio, GLib, GObject, Secret  # noqa: E402

from . import cloud  # noqa: E402
from .backup import export_backup  # noqa: E402
from .cloud import CloudError, Destination, Item, Manifest  # noqa: E402
from .db import AUDIO, LABELS, PHOTO, VIDEO, Project, now_iso  # noqa: E402
from .delivery import Selection  # noqa: E402
from .media import base_directory  # noqa: E402

_UUID = re.compile(r'[0-9a-f]{32}|[0-9a-f-]{36}')


def _sent_beside(top: Path, path: Path) -> bool:
    """Whether a file is in a media folder another computer sent beside
    Carnet/ in the mirror `top` (`cloud.choose_media_folder`)."""
    if top not in path.parents:
        return False
    return (top / path.relative_to(top).parts[0] / cloud.MARKER).is_file()


CHECK_SECONDS = 10 * 60
VERIFY_EVERY_HOURS = 24         # what the server holds, looked at again
SPEED_SAMPLE = 4_000_000       # bytes sent before a speed is believed
FIRST_DELAY_SECONDS = 20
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
class ProjectCloud:
    """How a project is sent (a setting of this computer)."""

    destination: str = ''       # Destination.id, '' for none
    auto: bool = True
    photos: str = 'all'         # PHOTOS
    videos: bool = True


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
    """Signal `changed` (a project's state moved: its uuid)."""

    __gtype_name__ = 'CarnetCloudService'
    __gsignals__ = {
        'changed': (GObject.SignalFlags.RUN_LAST, None, (str,)),
    }

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.running: str = ''          # uuid of the project being sent
        self.progress = (0, 0)          # bytes sent, bytes to send
        self._stop: threading.Event | None = None
        self._cancellable: Gio.Cancellable | None = None
        self._again: set[str] = set()
        # The projects already tried in this round (since the last
        # tick): one whose server fails is not tried again before the
        # next, and never keeps the others from being sent.
        self._tried: set[str] = set()
        self._delay = 0
        monitor = Gio.NetworkMonitor.get_default()
        monitor.connect('network-changed', self._on_network)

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
            bool(data.get('videos', True)))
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
            Path(file.get_path()) == Path(self.base_mirror())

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
        'failed': {key: error}, 'error': '', 'at': ISO time} of a project
        on this computer, towards its server: what was sent to another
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

    # -- what to send -----------------------------------------------------

    def items(self, project: Project, settings: ProjectCloud,
              backup: Path | None) -> list[Item]:
        """The files of a project to have on its server."""
        db = self.db
        found = []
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
        mirror = (Path(local) / cloud.ROOT).resolve() if local else None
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
                        and not chosen.wants(item)):
                    continue
                kind = 'chosen' if chosen.wants(item) else 'photo'
            elif item.kind == VIDEO:
                if not settings.videos:
                    continue
                kind = 'video'
            elif item.kind == AUDIO:
                kind = 'audio'
            else:
                continue
            path = db.locate(item, root, paths)
            if path is None or not path.is_file():
                continue
            if mirror is not None and (
                    mirror in path.resolve().parents
                    or _sent_beside(Path(local).resolve(), path.resolve())):
                continue
            relative = f'media/{item.rel_path}'
            found.append(Item(item.uuid, path, relative, kind,
                              path.stat().st_size, cloud.signature_of(path)))
            for sidecar in (path.with_suffix('.xmp'),
                            path.with_name(path.name + '.xmp')):
                if sidecar.is_file():
                    found.append(Item(
                        f'{item.uuid}:{sidecar.name}', sidecar,
                        str(Path(relative).parent / sidecar.name),
                        'sidecar', sidecar.stat().st_size,
                        cloud.signature_of(sidecar)))
        return found

    def summary(self, project: Project) -> Summary:
        """What a project has here, and how much of it the server has."""
        settings = self.settings(project)
        state = self.state(project)
        sent = state.get('sent') or {}
        items = self.items(project, settings, None)
        size = state.get('project_size')
        items.append(Item('project', Path(), 'project.zip', 'project',
                          size if isinstance(size, int) else 0,
                          project.updated_at))
        done = [i for i in items if sent.get(i.key) == i.signature]
        return Summary(len(items), sum(i.size for i in items),
                       len(done), sum(i.size for i in done),
                       len(state.get('failed') or {}))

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
        for destination in self.destinations():
            folder = self.mirror_folder(destination)
            if folder and (path == Path(folder)
                           or Path(folder) in path.parents):
                return True
        # The mirror of `base_mirror` holds only Carnet/<project uuid>/: a
        # project titled "Carnet" may have its own folder named so there.
        base = Path(self.base_mirror())
        implicit = base / cloud.ROOT
        if implicit in path.parents:
            return _UUID.fullmatch(path.relative_to(implicit).parts[0]) \
                is not None
        # Beside it, the media another computer sent in a folder of their
        # own, marked as the project's (`cloud.choose_media_folder`).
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

    def base_mirror(self) -> str:
        """The mirror of this computer when the person gave none: the
        folder of the media (Preferences > General), where another
        computer reaching this one over SSH sends its own."""
        return base_directory(self.db)

    def mirror_folders(self) -> list[str]:
        """The folders of this computer that hold mirrors: those the
        person gave, then `base_mirror`."""
        found = []
        for destination in self.destinations():
            folder = self.mirror_folder(destination)
            if folder and not destination.encrypt and folder not in found:
                found.append(folder)
        base = self.base_mirror()
        if base and base not in found:
            found.append(base)
        return found

    def tell_where(self) -> None:
        """Tell the other computers, beside the database, where the
        mirror is here (see `cloud.find_mirror`)."""
        if getattr(self.db, 'path', None) is not None:
            cloud.write_whereabouts(self.db.path.parent,
                                    self.mirror_folders()[0])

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
                former = Path(local) / cloud.ROOT / project.uuid / 'media'
                if current and Path(current).is_dir() and \
                        Path(current) != former:
                    continue        # this computer has its own
                self.db.set_media_root(project.uuid, str(media))
                linked += 1
        return linked

    def start(self) -> None:
        GLib.timeout_add_seconds(FIRST_DELAY_SECONDS, self._tick_once)
        self.link_mirrors()
        GLib.timeout_add_seconds(CHECK_SECONDS, self._tick)

    def _tick_once(self) -> bool:
        self.run()
        return GLib.SOURCE_REMOVE

    def _tick(self) -> bool:
        self.run()
        return GLib.SOURCE_CONTINUE

    def _on_network(self, monitor, available: bool) -> None:
        if available:
            self.soon()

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
        if self.why_waiting() and not force:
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
            if self._send(project, settings):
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
        todo = [i for i in items if sent.get(i.key) != i.signature]
        if not todo:
            return False
        passphrase = lookup_passphrase(destination) \
            if destination.encrypt else ''
        if destination.encrypt and not passphrase:
            self._record(project, {}, {}, _(
                'The passphrase of this server is not in the keyring: '
                'set it again in the preferences.'))
            return False
        info = Manifest(project.uuid, project.title, project.updated_at,
                        Path(self.db.media_root(project.uuid) or '').name)
        stop = self._begin(project)
        cancellable = self._cancellable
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

        def work() -> None:
            report, error = None, ''
            try:
                keys = cloud.open_keys(destination, passphrase, create=True)
                started = time.monotonic()
                report = cloud.send_project(destination, keys, info, items,
                                            stop, moved, limit, cancellable)
                elapsed = time.monotonic() - started
                if done[0] >= SPEED_SAMPLE and elapsed > 0:
                    GLib.idle_add(self._speed, destination,
                                  done[0] / elapsed)
            except CloudError as failure:
                error = str(failure)
            except Exception as failure:  # noqa: BLE001 - keep Carnet up
                error = f'{type(failure).__name__}: {failure}'
                print(f'carnet: sending failed: {error}', file=sys.stderr)
            GLib.idle_add(self._sent, project, task, items, report, error,
                          backup, destination.id)

        threading.Thread(target=work, daemon=True).start()
        self.emit('changed', project.uuid)
        return True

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
            report, error = None, ''
            try:
                keys = cloud.open_keys(destination, passphrase,
                                       create=False)
                report = cloud.check_project(destination, keys,
                                             project.uuid, stop, cancellable)
            except CloudError as failure:
                error = str(failure)
            except Exception as failure:  # noqa: BLE001 - keep Carnet up
                error = f'{type(failure).__name__}: {failure}'
                print(f'carnet: checking failed: {error}', file=sys.stderr)
            GLib.idle_add(self._verified, project, task, report, error,
                          destination.id)

        threading.Thread(target=work, daemon=True).start()
        self.emit('changed', project.uuid)
        return True

    def _verified(self, project: Project, task,
                  report: cloud.Check | None, error: str,
                  destination: str) -> bool:
        task.finish()
        stopped = self._end()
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
        else:
            # Not concluded (no network…): tried again at the next tick.
            state['verify_error'] = error
        self.db.set_setting(f'cloud_state:{project.uuid}', json.dumps(state))
        self.emit('changed', project.uuid)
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
              backup: Path | None, destination: str) -> bool:
        task.finish()
        stopped = self._end()
        signatures = {i.key: i.signature for i in items}
        sizes = {i.key: i.size for i in items}
        if report is not None:
            sent = {k: signatures[k] for k in report.sent + report.present
                    if k in signatures}
            self._record(project, sent, report.failed, error,
                         sizes['project'] if 'project' in sent else None,
                         destination)
        else:
            self._record(project, {}, {}, error, destination=destination)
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
