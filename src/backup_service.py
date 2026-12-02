# backup_service.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Automatic backups (see `backup.auto_backup`) while Carnet is open.

When switched on, a backup is written into the chosen folder once a day
(or once a week): checked when Carnet starts, every hour, and when it
quits. The last archives are kept, the older ones removed.
"""

from __future__ import annotations

import sys
import threading
from datetime import datetime, timedelta

from gi.repository import GLib, GObject

from .backup import BackupError, auto_backup
from .db import Database

CHECK_SECONDS = 3600
FIRST_DELAY_SECONDS = 20
INTERVALS = {'daily': timedelta(days=1), 'weekly': timedelta(days=7)}


class BackupService(GObject.Object):
    """Signals: `finished` (path of the archive or '', error text)."""

    __gtype_name__ = 'CarnetBackupService'
    __gsignals__ = {
        'started': (GObject.SignalFlags.RUN_LAST, None, ()),
        'finished': (GObject.SignalFlags.RUN_LAST, None, (str, str)),
    }

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.running = False
        self.last_error = ''
        self._timer = 0

    @property
    def db(self) -> Database:
        return self.app.db

    @property
    def folder(self) -> str:
        return self.db.get_setting('backup_folder')

    @property
    def automatic(self) -> bool:
        return self.db.get_setting('backup_auto') == '1' and bool(
            self.folder)

    @property
    def keep(self) -> int:
        try:
            return max(1, int(self.db.get_setting('backup_keep', '10')))
        except ValueError:
            return 10

    def due(self) -> bool:
        """Whether the last automatic backup is old enough."""
        interval = INTERVALS.get(self.db.get_setting('backup_interval'),
                                 INTERVALS['daily'])
        last = self.db.get_setting('backup_last')
        try:
            return datetime.now() - datetime.fromisoformat(last) >= interval
        except ValueError:
            return True

    def start(self) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        if self.automatic:
            GLib.timeout_add_seconds(FIRST_DELAY_SECONDS, self._first)
            self._timer = GLib.timeout_add_seconds(CHECK_SECONDS,
                                                   self._tick)

    def _first(self) -> bool:
        self._tick()
        return GLib.SOURCE_REMOVE

    def _tick(self) -> bool:
        if self.automatic and self.due():
            self.run()
        return GLib.SOURCE_CONTINUE

    def run(self) -> None:
        """Back up now, in a worker thread."""
        if self.running or self.db.path is None or not self.folder:
            return
        self.app.flush_windows()
        self.running = True
        self.emit('started')
        path, folder, keep = self.db.path, self.folder, self.keep

        def work() -> None:
            target, error = '', ''
            try:
                db = Database(path)
                try:
                    target = str(auto_backup(db, folder, keep))
                finally:
                    db.close()
            except (BackupError, OSError) as failure:
                error = str(failure)
            GLib.idle_add(self._done, target, error)

        threading.Thread(target=work, daemon=True).start()

    def _done(self, target: str, error: str) -> bool:
        self.running = False
        self.last_error = error
        if target:
            self.db.set_setting('backup_last',
                                datetime.now().isoformat(timespec='seconds'))
        else:
            self.app.notify_backup_failed(error)
        self.emit('finished', target, error)
        return GLib.SOURCE_REMOVE

    def run_before_quitting(self) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        if not (self.automatic and self.due()):
            return
        try:
            auto_backup(self.db, self.folder, self.keep)
            self.db.set_setting('backup_last',
                                datetime.now().isoformat(timespec='seconds'))
        except (BackupError, OSError) as error:
            print(f'carnet: automatic backup failed: {error}',
                  file=sys.stderr)
