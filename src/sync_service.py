# sync_service.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Runs the synchronisation (see `sync` and `cloud_sync`) while Carnet is
open, through one of the Cloud's servers (`sync_destination`).

When it is switched on, Carnet synchronises shortly after starting, then
every minute, and when it quits. The work happens in a worker thread with
its own database connection; the windows are told what changed.
"""

from __future__ import annotations

import shutil
import sys
import threading
import time
from gettext import gettext as _
from pathlib import Path
from uuid import uuid4

from gi.repository import GLib, GObject

from . import cloud, cloud_sync
from .cloud import CloudError, Destination
from .cloud_service import lookup_passphrase, own_mirror, own_mirrors, \
    own_sync
from .db import Database
from .guards import valid_id
from .sync import DEVICES, SyncError, SyncReport, device_id

INTERVAL_SECONDS = 60
FIRST_DELAY_SECONDS = 3
QUIT_WAIT_SECONDS = 15          # at most, for the last one when quitting


def sync_destination(db: Database) -> Destination | None:
    """The server the computers synchronise through, if one is chosen."""
    uid = db.get_setting('sync_destination')
    return next((d for d in cloud.load_destinations(db) if d.id == uid),
                None)


def adopt_shared_folder(db: Database) -> None:
    """The shared folder of earlier versions (Syncthing) becomes a server
    of the Cloud: a folder of this computer, without encryption."""
    folder = db.get_setting('sync_folder')
    if not folder or db.get_setting('sync_destination'):
        return
    destination = Destination(uuid4().hex, _('Shared folder'),
                              Path(folder).as_uri(), False)
    cloud.save_destinations(db, cloud.load_destinations(db)
                            + [destination])
    db.set_setting('sync_destination', destination.id)
    db.set_setting('sync_folder', '')


def adopt_base_mirror(db: Database) -> bool:
    """Another computer reaching this one over SSH sends into the mirror
    of this one (`own_mirror`, told: `cloud.find_mirror`) and
    synchronises there. When this computer synchronises through nothing
    yet, that folder becomes its server, switched on: nothing to do
    here. Whether it was adopted."""
    if db.get_setting('sync_destination'):
        return False
    own = device_id(db)
    # Beside the database (`own_sync`), else where a former mirror is.
    places = ([(own_mirror(db), own_sync(db))] if own_sync(db) else []) + \
        [(base, None) for base in own_mirrors(db)[:-1]]
    for base, sync in places:
        devices = (sync or cloud.mirror_root(base)) / cloud_sync.SYNC / \
            DEVICES
        try:
            if any(entry.is_dir() and entry.name != own
                   and valid_id(entry.name) for entry in devices.iterdir()):
                break
        except OSError:
            continue
    else:
        return False
    destination = Destination(uuid4().hex, _('This computer'),
                              base.as_uri(), False,
                              str(sync) if sync else '')
    cloud.save_destinations(db, cloud.load_destinations(db)
                            + [destination])
    db.set_setting('sync_destination', destination.id)
    db.set_setting('sync_auto', '1')
    return True


def follow(db: Database, destination: Destination) -> None:
    """The Carnet of the computer reached over SSH moved its mirror
    (`cloud.follow_mirror`): this computer follows it, for the
    synchronisation and the media sent there alike."""
    try:
        if not cloud.follow_mirror(destination):
            return
    except (CloudError, GLib.Error):
        return                      # the synchronisation says what fails
    destinations = cloud.load_destinations(db)
    for known in destinations:
        if known.id == destination.id:
            known.uri, known.sync = destination.uri, destination.sync
    cloud.save_destinations(db, destinations)


def synchronise(db: Database, destination: Destination,
                passphrase: str) -> SyncReport:
    """One synchronisation (blocking). Raises CloudError or SyncError."""
    keys = cloud.open_keys(destination, passphrase, create=True)
    return cloud_sync.synchronize_via(db, destination, keys)


def forget_cache(db: Database) -> None:
    """Remove this computer's copy of what the others published (before
    a border: it holds their copies of every project)."""
    destination = sync_destination(db)
    if destination is not None:
        shutil.rmtree(cloud_sync.cache_dir(destination), ignore_errors=True)


class SyncService(GObject.Object):
    """Signals: `started`, `finished` (SyncReport or None, error text)."""

    __gtype_name__ = 'CarnetSyncService'
    __gsignals__ = {
        'started': (GObject.SignalFlags.RUN_LAST, None, ()),
        'finished': (GObject.SignalFlags.RUN_LAST, None, (object, str)),
    }

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.running = False
        self.last_report: SyncReport | None = None
        self.last_error = ''
        self._timer = 0
        self._worker: threading.Thread | None = None
        adopt_shared_folder(app.db)
        adopt_base_mirror(app.db)

    @property
    def db(self) -> Database:
        return self.app.db

    @property
    def destination(self) -> Destination | None:
        return sync_destination(self.db)

    def set_destination(self, uid: str) -> None:
        self.db.set_setting('sync_destination', uid)
        self.last_error = ''
        self.start()

    @property
    def automatic(self) -> bool:
        # On unless turned off: a server chosen synchronises by itself.
        return (self.db.get_setting('sync_auto', '1') != '0'
                and self.destination is not None)

    def set_automatic(self, value: bool) -> None:
        self.db.set_setting('sync_auto', '1' if value else '0')
        self.db.set_setting('sync_paused', '')
        self.start()

    def pause(self) -> None:
        """Switched off by Carnet itself, for a project put away (see
        `border`), and not by the person: it comes back with `resume`."""
        if self.automatic:
            self.set_automatic(False)
            self.db.set_setting('sync_paused', '1')

    def resume(self) -> bool:
        """End a `pause`, once no project is put away any more. Whether
        the synchronisation started again."""
        if self.db.get_setting('sync_paused') != '1' \
                or self.db.hidden_projects():
            return False
        self.set_automatic(True)
        return self.automatic

    def start(self) -> None:
        """(Re)start the timer: first run soon, then every minute. The
        timer runs even when switched off: another computer may start
        sending here (`adopt_base_mirror`)."""
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        if self.automatic:
            GLib.timeout_add_seconds(FIRST_DELAY_SECONDS, self._first)
        self._timer = GLib.timeout_add_seconds(INTERVAL_SECONDS, self._tick)

    def _first(self) -> bool:
        self._tick()
        return GLib.SOURCE_REMOVE

    def _tick(self) -> bool:
        if self.db is not None and self.destination is None:
            adopt_base_mirror(self.db)
        if self.automatic:
            self.run()
        return GLib.SOURCE_CONTINUE

    def _passphrase(self, destination: Destination) -> str | None:
        """The server's passphrase ('' for a mirror), None if missing."""
        if not destination.encrypt:
            return ''
        return lookup_passphrase(destination) or None

    def run(self) -> None:
        """Synchronise now, in a worker thread."""
        destination = self.destination
        if self.running or self.db.path is None or destination is None:
            return
        passphrase = self._passphrase(destination)
        if passphrase is None:
            self._done(None, _('The passphrase of this server is not in '
                               'the keyring: give it in Preferences › '
                               'Cloud.'))
            return
        self.app.flush_windows()
        self.running = True
        self.emit('started')
        path = self.db.path

        def work() -> None:
            report, error = None, ''
            try:
                db = Database(path)
                try:
                    follow(db, destination)
                    report = synchronise(db, destination, passphrase)
                finally:
                    db.close()
            except (SyncError, CloudError, OSError) as failure:
                error = str(failure)
            except Exception as failure:   # noqa: BLE001 - keep Carnet up
                error = f'{type(failure).__name__}: {failure}'
                print(f'carnet: synchronisation failed: {error}',
                      file=sys.stderr)
            GLib.idle_add(self._done, report, error)

        self._worker = threading.Thread(target=work, daemon=True)
        self._worker.start()

    def _done(self, report: SyncReport | None, error: str) -> bool:
        self.running = False
        self.last_report = report
        self.last_error = error
        if report is not None and (report.changed
                                   or report.deleted_projects):
            self.app.on_synced(report)
        self.emit('finished', report, error)
        return GLib.SOURCE_REMOVE

    def run_before_quitting(self) -> SyncReport | None:
        """Send this machine's last changes to the others (blocking);
        what it brought."""
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        destination = self.destination
        if not self.automatic or destination is None:
            return None
        passphrase = self._passphrase(destination)
        if passphrase is None:
            return None
        path = self.db.path
        if path is None:
            return None
        # The window is closed already: a server that does not answer
        # never keeps Carnet running unseen. What is not sent now is at
        # the next start.
        until = time.monotonic() + QUIT_WAIT_SECONDS
        worker = self._worker
        if worker is not None and worker.is_alive():
            # One under way: never two at once (they share their files).
            worker.join(QUIT_WAIT_SECONDS)
            if worker.is_alive():
                print('carnet: last synchronisation skipped: one is still '
                      'running', file=sys.stderr)
                return None
        reports: list[SyncReport] = []

        def work() -> None:
            try:
                db = Database(path)
                try:
                    reports.append(synchronise(db, destination, passphrase))
                finally:
                    db.close()
            except Exception as error:  # noqa: BLE001 - Carnet is leaving
                print(f'carnet: last synchronisation failed: {error}',
                      file=sys.stderr)

        last = threading.Thread(target=work, daemon=True)
        last.start()
        last.join(max(0.0, until - time.monotonic()))
        if last.is_alive():
            print('carnet: last synchronisation given up: the server does '
                  'not answer', file=sys.stderr)
        return reports[0] if reports else None
