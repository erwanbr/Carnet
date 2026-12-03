# checkin.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Check-ins: "I'm safe", and an alert when it does not come.

During a reportage the reporter says "I'm safe" (a button): it promises
the next check-in within some hours. The word goes to the server the
computers synchronise through (sealed if it is encrypted), under
Carnet/checkin/<computer>. A computer left at home (`carnet guard`, run
every quarter of an hour by a systemd timer) reads it; when the promised
time has passed, it alerts once through ntfy (an app on the phones of
the newsroom or the family subscribes to a secret topic).

Only a person's gesture moves the deadline. Carnet also says, by itself,
when it was last online ("last seen"): it is told in the alert, never
taken for a check-in — a laptop taken away and left on must not reassure
anybody. This module does not import GTK.
"""

from __future__ import annotations

import base64
import json
import secrets
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from gi.repository import Gio

from . import cloud
from .cloud import CloudError, Destination, Keys

FOLDER = 'checkin'
HOURS = (6, 12, 24, 48, 72)         # choices of the next check-in
GRACE = timedelta(minutes=30)       # before the alert
NTFY = 'https://ntfy.sh/'


@dataclass
class Checkin:
    """What a computer last said."""

    device: str
    name: str = ''
    at: str = ''                # the last "I'm safe" (ISO UTC)
    until: str = ''             # the next one is due before (ISO UTC)
    seen: str = ''              # last online, by itself (ISO UTC)
    stopped: bool = False       # check-ins ended (back home)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec='seconds')


def parse(text: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _file(destination: Destination, device: str) -> Gio.File:
    return destination.root.get_child(FOLDER).get_child(device)


def read(destination: Destination, keys: Keys | None,
         device: str) -> Checkin | None:
    data = cloud._read_all(_file(destination, device))
    if data is None:
        return None
    try:
        values = json.loads(keys.open(data) if keys else data)
    except (ValueError, CloudError):
        return None
    if not isinstance(values, dict):
        return None
    return Checkin(device, str(values.get('name', '')),
                   str(values.get('at', '')), str(values.get('until', '')),
                   str(values.get('seen', '')),
                   bool(values.get('stopped', False)))


def write(destination: Destination, keys: Keys | None,
          checkin: Checkin) -> None:
    folder = destination.root.get_child(FOLDER)
    cloud.mount(folder)
    cloud._make_dirs(folder, None)
    data = json.dumps(checkin.__dict__).encode()
    cloud._write_all(_file(destination, checkin.device),
                     keys.seal(data) if keys else data)


def read_all(destination: Destination, keys: Keys | None
             ) -> list[Checkin]:
    """Every computer's last word."""
    folder = destination.root.get_child(FOLDER)
    cloud.mount(folder)
    found = []
    try:
        children = folder.enumerate_children(
            'standard::name', Gio.FileQueryInfoFlags.NONE, None)
    except Exception:               # noqa: BLE001 - none yet
        return []
    for info in children:
        name = info.get_name()
        if name.startswith('.'):
            continue
        checkin = read(destination, keys, name)
        if checkin is not None:
            found.append(checkin)
    return found


def safe(destination: Destination, keys: Keys | None, device: str,
         name: str, hours: int) -> Checkin:
    """I'm safe: the next check-in within `hours`."""
    moment = now_utc()
    checkin = read(destination, keys, device) or Checkin(device)
    checkin.name, checkin.at, checkin.seen = name, iso(moment), iso(moment)
    checkin.until = iso(moment + timedelta(hours=hours))
    checkin.stopped = False
    write(destination, keys, checkin)
    return checkin


def stop(destination: Destination, keys: Keys | None, device: str,
         name: str) -> None:
    """Back home: no more alerts."""
    checkin = read(destination, keys, device) or Checkin(device)
    checkin.name, checkin.stopped, checkin.until = name, True, ''
    checkin.seen = iso(now_utc())
    write(destination, keys, checkin)


def seen(destination: Destination, keys: Keys | None, device: str,
         name: str) -> None:
    """Carnet is online here: said, without moving the deadline."""
    checkin = read(destination, keys, device)
    if checkin is None or checkin.stopped:
        return                      # no check-ins going on
    checkin.name, checkin.seen = name, iso(now_utc())
    write(destination, keys, checkin)


def overdue(checkin: Checkin, moment: datetime | None = None) -> bool:
    """Whether the promised check-in has not come (with a margin)."""
    until = parse(checkin.until)
    if checkin.stopped or until is None:
        return False
    return (moment or now_utc()) > until + GRACE


def new_topic() -> str:
    """A topic nobody can guess."""
    return NTFY + 'carnet-' + secrets.token_urlsafe(18)


def alert(address: str, title: str, message: str) -> None:
    """Send an urgent notification through ntfy (raises OSError)."""
    if not address.startswith(('https://', 'http://')):
        address = NTFY + address
    request = urllib.request.Request(
        address, data=message.encode(), method='POST',
        # RFC 2047: a title in any language through a latin-1 header.
        headers={'Title': '=?UTF-8?B?' + base64.b64encode(
                     title.encode()).decode() + '?=',
                 'Priority': 'urgent', 'Tags': 'warning'})
    with urllib.request.urlopen(request, timeout=30) as response:
        response.read()


def alert_text(checkin: Checkin) -> tuple[str, str]:
    """The title and message of an alert (in the guard's language)."""
    from gettext import gettext as _
    name = checkin.name or checkin.device[:8]

    def local(text: str) -> str:
        moment = parse(text)
        return moment.astimezone().strftime('%x %H:%M') if moment \
            else _('never')

    title = _('%s has not checked in') % name
    message = _('The check-in was due before %(until)s. Last "I\'m '
                'safe": %(at)s. Carnet last seen online: %(seen)s.') % {
        'until': local(checkin.until), 'at': local(checkin.at),
        'seen': local(checkin.seen)}
    return title, message


def guard(db, destination: Destination, keys: Keys | None, own: str,
          send=alert, moment: datetime | None = None) -> list[Checkin]:
    """One look at the others' check-ins (`carnet guard`): alert once for
    each check-in that did not come. Returns those alerted now."""
    address = db.get_setting('guard_address')
    alerted = []
    for checkin in read_all(destination, keys):
        if checkin.device == own:
            continue
        key = f'guard_alerted:{checkin.device}'
        if not overdue(checkin, moment):
            if db.get_setting(key):
                db.set_setting(key, '')     # back: the next one alerts
            continue
        if db.get_setting(key) == checkin.until or not address:
            continue
        title, message = alert_text(checkin)
        send(address, title, message)
        db.set_setting(key, checkin.until)
        alerted.append(checkin)
    return alerted
