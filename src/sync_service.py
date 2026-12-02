# sync_service.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Runs the synchronisation (see `sync`) while Carnet is open.

When it is switched on, Carnet synchronises shortly after starting, then
every minute, and when it quits. The work happens in a worker thread with
its own database connection; the windows are told what changed.
"""

from __future__ import annotations

import sys
import threading

from gi.repository import GLib, GObject

from .db import Database
from .sync import SyncError, SyncReport, sync_folder, synchronize

INTERVAL_SECONDS = 60
FIRST_DELAY_SECONDS = 3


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

    @property
    def db(self) -> Database:
        return self.app.db

    @property
    def automatic(self) -> bool:
        return (self.db.get_setting('sync_auto') == '1'
                and bool(sync_folder(self.db)))

    def set_automatic(self, value: bool) -> None:
        self.db.set_setting('sync_auto', '1' if value else '0')
        self.start()

    def start(self) -> None:
        """(Re)start the timer: first run soon, then every minute."""
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        if self.automatic:
            GLib.timeout_add_seconds(FIRST_DELAY_SECONDS, self._first)
            self._timer = GLib.timeout_add_seconds(INTERVAL_SECONDS,
                                                   self._tick)

    def _first(self) -> bool:
        self._tick()
        return GLib.SOURCE_REMOVE

    def _tick(self) -> bool:
        if self.automatic:
            self.run()
        return GLib.SOURCE_CONTINUE

    def run(self) -> None:
        """Synchronise now, in a worker thread."""
        if self.running or self.db.path is None:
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
                    report = synchronize(db)
                finally:
                    db.close()
            except (SyncError, OSError) as failure:
                error = str(failure)
            except Exception as failure:   # noqa: BLE001 - keep Carnet up
                error = f'{type(failure).__name__}: {failure}'
                print(f'carnet: synchronisation failed: {error}',
                      file=sys.stderr)
            GLib.idle_add(self._done, report, error)

        threading.Thread(target=work, daemon=True).start()

    def _done(self, report: SyncReport | None, error: str) -> bool:
        self.running = False
        self.last_report = report
        self.last_error = error
        if report is not None and (report.changed
                                   or report.deleted_projects):
            self.app.on_synced(report)
        self.emit('finished', report, error)
        return GLib.SOURCE_REMOVE

    def run_before_quitting(self) -> None:
        """Write this machine's last changes for the others (blocking)."""
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        if not self.automatic:
            return
        try:
            synchronize(self.db)
        except (SyncError, OSError) as error:
            print(f'carnet: last synchronisation failed: {error}',
                  file=sys.stderr)
