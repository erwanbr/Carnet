# calendar_service.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Keeps a GNOME calendar and task list in step with Carnet's agenda.

Chosen in Preferences › Privacy (per computer: `gnome_calendar` and
`gnome_tasks` in `local_settings`). Carnet copies its entries shortly
after starting, a few seconds after the agenda changes, and checks every
minute for changes coming from elsewhere (synchronisation, a restored
backup, a project put away at a border). The calendars are written from
a worker thread; the database is only read in the main one.
"""

from __future__ import annotations

import sys
import threading

from gi.repository import GLib, GObject

from . import gnome_calendar
from .calendar_export import entries, fingerprint
from .db import TASK, Database
from .gnome_calendar import EVENTS, TASKS, CalendarError

CHECK_SECONDS = 60
DELAY_SECONDS = 3
SETTINGS = {EVENTS: 'gnome_calendar', TASKS: 'gnome_tasks'}


class CalendarService(GObject.Object):
    """Signal `finished` (error text, '' when all went well)."""

    __gtype_name__ = 'CarnetCalendarService'
    __gsignals__ = {
        'finished': (GObject.SignalFlags.RUN_LAST, None, (str,)),
    }

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.running = False
        self.again = False
        self.last_error = ''
        self.last_report: dict[str, gnome_calendar.Report] = {}
        self._copied = ''           # what was copied last, and where
        self._delay = 0
        # Calendars left for another: Carnet's entries are taken out.
        self._leaving: list[tuple[str, str]] = []

    @property
    def db(self) -> Database:
        return self.app.db

    def target(self, kind: str) -> str:
        """The UID of the chosen calendar or task list ('' if none)."""
        return self.db.get_setting(SETTINGS[kind])

    def set_target(self, kind: str, uid: str) -> None:
        old = self.target(kind)
        if old == uid:
            return
        if old:
            self._leaving.append((kind, old))
        self.db.set_setting(SETTINGS[kind], uid)
        self.changed()

    @property
    def active(self) -> bool:
        return gnome_calendar.available() and bool(
            self.target(EVENTS) or self.target(TASKS) or self._leaving)

    def start(self) -> None:
        GLib.timeout_add_seconds(CHECK_SECONDS, self._tick)
        self.changed()

    def _tick(self) -> bool:
        self.run()
        return GLib.SOURCE_CONTINUE

    def changed(self) -> None:
        """The agenda changed: copy it in a few seconds."""
        if self._delay:
            GLib.source_remove(self._delay)
        self._delay = GLib.timeout_add_seconds(DELAY_SECONDS, self._delayed)

    def _delayed(self) -> bool:
        self._delay = 0
        self.run()
        return GLib.SOURCE_REMOVE

    def _prepare(self, force: bool) -> tuple | None:
        """(signature, [(kind, calendar uid, wanted entries)]), or None
        if nothing changed since the last copy."""
        if not self.active or self.db is None:
            return None
        found = entries(self.db)
        targets = {kind: self.target(kind) for kind in (EVENTS, TASKS)}
        signature = f'{targets}:{fingerprint(found)}'
        if signature == self._copied and not force and not self._leaving:
            return None
        wanted = {
            EVENTS: {u: e for u, e in found.items() if e.kind != TASK},
            TASKS: {u: e for u, e in found.items() if e.kind == TASK},
        }
        jobs = [(kind, uid, {}) for kind, uid in self._leaving
                if uid != targets[kind]]
        self._leaving = []
        jobs += [(kind, uid, wanted[kind])
                 for kind, uid in targets.items() if uid]
        return signature, jobs

    @staticmethod
    def _copy(jobs: list) -> tuple[dict, str]:
        reports, errors = {}, []
        for kind, uid, wanted in jobs:
            try:
                reports[kind] = gnome_calendar.copy(uid, kind, wanted)
            except CalendarError as error:
                errors.append(str(error))
            except Exception as error:  # noqa: BLE001 - keep Carnet up
                errors.append(f'{type(error).__name__}: {error}')
                print(f'carnet: calendar copy failed: {error}',
                      file=sys.stderr)
        return reports, '\n'.join(errors)

    def run(self, force: bool = False) -> None:
        """Copy the agenda if it changed since the last copy."""
        if self.running:
            self.again = True
            return
        prepared = self._prepare(force)
        if prepared is None:
            return
        signature, jobs = prepared
        self.running = True

        def work() -> None:
            reports, error = self._copy(jobs)
            GLib.idle_add(self._done, signature, reports, error)

        threading.Thread(target=work, daemon=True).start()

    def run_before_quitting(self) -> None:
        """Copy the last changes (blocking): a project just put away at
        a border must leave the calendar even if Carnet quits at once."""
        if self._delay:
            GLib.source_remove(self._delay)
            self._delay = 0
        prepared = None if self.running else self._prepare(False)
        if prepared is not None:
            self._copy(prepared[1])

    def _done(self, signature: str, reports: dict, error: str) -> bool:
        self.running = False
        self.last_report = reports
        self.last_error = error
        if not error:
            self._copied = signature
        self.emit('finished', error)
        if self.again:
            self.again = False
            self.run()
        return GLib.SOURCE_REMOVE
