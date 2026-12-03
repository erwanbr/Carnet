# checkin_service.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Check-ins in the application (see `checkin`): "I'm safe", "back
home", the "last seen" said by itself every half hour, and the systemd
timer of the computer that watches over them (`carnet guard`)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from gi.repository import Gio, GLib, GObject

from . import checkin, cloud
from .cloud import CloudError
from .cloud_service import lookup_passphrase
from .sync import device_id, device_name
from .sync_service import sync_destination

SEEN_SECONDS = 30 * 60
UNIT = 'carnet-guard'


class CheckinService(GObject.Object):
    """Signal `changed`: the deadline moved (or check-ins stopped)."""

    __gtype_name__ = 'CarnetCheckinService'
    __gsignals__ = {'changed': (GObject.SignalFlags.RUN_LAST, None, ())}

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.db = app.db
        GLib.timeout_add_seconds(60, self._seen_once)
        GLib.timeout_add_seconds(SEEN_SECONDS, self._seen_tick)

    # -- state ------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        """Check-ins are used on this computer (Preferences › Safety)."""
        return self.db.get_setting('checkin_enabled') == '1'

    @property
    def hours(self) -> int:
        value = self.db.get_setting('checkin_hours', '24')
        return int(value) if value.isdigit() and int(value) in \
            checkin.HOURS else 24

    @property
    def until(self) -> str:
        """The next check-in is due before (ISO UTC), '' if none."""
        return self.db.get_setting('checkin_until')

    def ready(self) -> str:
        """'' when check-ins can be sent, else what is missing."""
        from gettext import gettext as _
        destination = sync_destination(self.db)
        if destination is None:
            return _('Choose the server your computers synchronise through '
                     '(Preferences › Cloud): check-ins go there.')
        if destination.encrypt and not lookup_passphrase(destination):
            return _('The passphrase of the server is not in the keyring '
                     '(Preferences › Cloud).')
        return ''

    def _keys(self, destination):
        if not destination.encrypt:
            return None
        return cloud.open_keys(destination, lookup_passphrase(destination))

    def _run(self, work: Callable, done: Callable[[str], None]) -> None:
        destination = sync_destination(self.db)
        own, name = device_id(self.db), device_name(self.db)

        def thread() -> None:
            error, result = '', None
            try:
                if destination is None:
                    raise CloudError('no server')
                result = work(destination, self._keys(destination), own,
                              name)
            except (CloudError, OSError, GLib.Error) as failure:
                error = str(failure)
            GLib.idle_add(finished, result, error)

        def finished(result, error: str) -> bool:
            if not error and isinstance(result, checkin.Checkin):
                self.db.set_setting('checkin_until', result.until)
            elif not error:
                self.db.set_setting('checkin_until', '')
            self.emit('changed')
            done(error)
            return GLib.SOURCE_REMOVE

        threading.Thread(target=thread, daemon=True).start()

    def safe(self, done: Callable[[str], None]) -> None:
        """I'm safe: the next check-in within the hours chosen."""
        hours = self.hours
        self._run(lambda d, k, own, name: checkin.safe(d, k, own, name,
                                                       hours), done)

    def stop(self, done: Callable[[str], None]) -> None:
        """Back home: no more alerts."""
        self._run(lambda d, k, own, name: checkin.stop(d, k, own, name),
                  done)

    # -- last seen --------------------------------------------------------

    def _seen_once(self) -> bool:
        self._seen_tick()
        return GLib.SOURCE_REMOVE

    def _seen_tick(self) -> bool:
        monitor = Gio.NetworkMonitor.get_default()
        if self.enabled and self.until and monitor.get_network_available() \
                and not self.ready():
            destination = sync_destination(self.db)
            own, name = device_id(self.db), device_name(self.db)

            def thread() -> None:
                try:
                    checkin.seen(destination, self._keys(destination), own,
                                 name)
                except (CloudError, OSError, GLib.Error):
                    pass            # said the next time
            threading.Thread(target=thread, daemon=True).start()
        return GLib.SOURCE_CONTINUE


# -- the computer that watches over -----------------------------------------

def _units_dir() -> Path:
    base = os.environ.get('XDG_CONFIG_HOME') or str(Path.home() / '.config')
    return Path(base) / 'systemd' / 'user'


def guard_command() -> list[str]:
    """How this Carnet is started, to run `carnet guard`."""
    launcher = Path(sys.argv[0]).resolve() if sys.argv and sys.argv[0] \
        else None
    if launcher is not None and launcher.is_file() and \
            os.access(launcher, os.X_OK):
        return [str(launcher), 'guard']
    found = shutil.which('carnet')
    return [found or 'carnet', 'guard']


def guard_installed() -> bool:
    return (_units_dir() / f'{UNIT}.timer').is_file()


def install_guard(command: list[str]) -> str:
    """Write and start the timer (every quarter of an hour, also after a
    sleep); returns an error text ('' when done)."""
    folder = _units_dir()
    folder.mkdir(parents=True, exist_ok=True)
    database = os.environ.get('CARNET_DB')
    environment = f'Environment=CARNET_DB={database}\n' if database else ''
    (folder / f'{UNIT}.service').write_text(
        '[Unit]\nDescription=Carnet: alert when a check-in did not come\n'
        'After=network-online.target\n\n'
        f'[Service]\nType=oneshot\n{environment}'
        f'ExecStart={" ".join(_quote(part) for part in command)}\n')
    (folder / f'{UNIT}.timer').write_text(
        '[Unit]\nDescription=Carnet: look at the check-ins\n\n'
        '[Timer]\nOnCalendar=*:0/15\nPersistent=true\n\n'
        '[Install]\nWantedBy=timers.target\n')
    return _systemctl('daemon-reload') or \
        _systemctl('enable', '--now', f'{UNIT}.timer')


def remove_guard() -> str:
    error = _systemctl('disable', '--now', f'{UNIT}.timer')
    for suffix in ('timer', 'service'):
        (_units_dir() / f'{UNIT}.{suffix}').unlink(missing_ok=True)
    return _systemctl('daemon-reload') or error


def _quote(part: str) -> str:
    return f'"{part}"' if any(c in part for c in ' "\\') else part


def _systemctl(*args: str) -> str:
    try:
        result = subprocess.run(['systemctl', '--user', *args],
                                stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as error:
        return str(error)
    return result.stderr.strip() if result.returncode else ''
