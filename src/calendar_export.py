# calendar_export.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The agenda of the projects as iCalendar events and tasks.

Carnet copies its agenda into a calendar and a task list of GNOME
(Evolution Data Server: local calendars and those of the online
accounts, Google, Nextcloud, Microsoft…), so that it shows in GNOME
Calendar, Evolution, on the phone. The copy goes one way: Carnet is the
reference, a change made in the calendar is overwritten.

Every copied entry has the UID `carnet-<uuid of the item>`, the category
"Carnet" and an X-CARNET-HASH property (a digest of what Carnet wrote):
two computers copying the same agenda write the same entries, an entry
only changes when the item changes, and the entries of deleted items
(or of projects put away in border mode) are recognised and removed.
Times are floating (no time zone): ten o'clock is ten o'clock where the
reportage takes place. This module does not import GTK.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .db import EVENT, TASK, AgendaItem, Database

PREFIX = 'carnet-'
CATEGORY = 'Carnet'
HASH_PROPERTY = 'X-CARNET-HASH'
PRODUCT = '-//Carnet//Carnet//EN'


@dataclass
class Entry:
    """What one agenda item becomes in a GNOME calendar or task list."""

    uid: str
    kind: str           # EVENT or TASK
    text: str           # VEVENT or VTODO, without its hash
    digest: str

    def component(self) -> str:
        """The iCalendar component, its hash included."""
        lines = self.text.split('\r\n')
        at = (lines.index('BEGIN:VALARM') if 'BEGIN:VALARM' in lines
              else len(lines) - 1)
        lines.insert(at, f'{HASH_PROPERTY}:{self.digest}')
        return '\r\n'.join(lines)


def escape(text: str) -> str:
    """An iCalendar TEXT value."""
    return (text.replace('\\', '\\\\').replace(';', '\\;')
            .replace(',', '\\,').replace('\r\n', '\n')
            .replace('\r', '\n').replace('\n', '\\n'))


def fold(line: str) -> str:
    """A content line folded at 75 octets (RFC 5545 §3.1)."""
    data = line.encode()
    if len(data) <= 75:
        return line
    parts, start, limit = [], 0, 75
    while start < len(data):
        end = min(start + limit, len(data))
        while end < len(data) and (data[end] & 0xC0) == 0x80:
            end -= 1            # never cut a character in two
        parts.append(data[start:end].decode())
        start, limit = end, 74
    return '\r\n '.join(parts)


def _day(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _time(day: date, value: str | None) -> datetime | None:
    try:
        hours, minutes = (int(part) for part in (value or '').split(':'))
        return datetime(day.year, day.month, day.day, hours, minutes)
    except ValueError:
        return None


def _stamp(updated_at: str) -> str:
    """DTSTAMP / LAST-MODIFIED, from Carnet's `updated_at` (UTC)."""
    try:
        moment = datetime.fromisoformat(updated_at.replace('Z', '+00:00'))
    except ValueError:
        moment = datetime(2026, 1, 1)
    return moment.strftime('%Y%m%dT%H%M%SZ')


def _description(item: AgendaItem, project_title: str) -> str:
    details = item.details.strip()
    footer = f'Carnet — {project_title}'
    return f'{details}\n\n{footer}' if details else footer


def entry(item: AgendaItem, project_title: str,
          reminder: int | None = None) -> Entry | None:
    """The calendar entry of an agenda item; None for an event without
    a day (a calendar cannot show it). With `reminder` (minutes), events
    ring that long before they start; those of a whole day, at 18:00 the
    day before."""
    day = _day(item.day)
    title = item.title or '…'
    lines = [f'UID:{PREFIX}{item.uuid}',
             f'SUMMARY:{escape(f"{title} · {project_title}")}',
             f'CATEGORIES:{CATEGORY}']
    if item.location.strip():
        lines.append(f'LOCATION:{escape(item.location.strip())}')
    lines.append(f'DESCRIPTION:{escape(_description(item, project_title))}')
    if item.kind == TASK:
        name = 'VTODO'
        if day is not None:
            lines.append(f'DUE;VALUE=DATE:{day:%Y%m%d}')
        if item.done:
            lines += ['STATUS:COMPLETED', 'PERCENT-COMPLETE:100']
        else:
            lines.append('STATUS:NEEDS-ACTION')
    else:
        if day is None:
            return None
        name = 'VEVENT'
        start = _time(day, item.start_time)
        if start is None:
            lines += [f'DTSTART;VALUE=DATE:{day:%Y%m%d}',
                      f'DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}',
                      'TRANSP:TRANSPARENT']
        else:
            end = _time(day, item.end_time)
            if end is None or end == start:
                end = start + timedelta(hours=1)
            elif end < start:           # past midnight
                end += timedelta(days=1)
            lines += [f'DTSTART:{start:%Y%m%dT%H%M%S}',
                      f'DTEND:{end:%Y%m%dT%H%M%S}']
    alarm = []
    if reminder is not None and item.kind != TASK:
        before = 6 * 60 if _time(day, item.start_time) is None else reminder
        alarm = ['BEGIN:VALARM', 'ACTION:DISPLAY',
                 f'DESCRIPTION:{escape(title)}',
                 f'TRIGGER:-PT{max(0, before)}M', 'END:VALARM']
    digest = hashlib.blake2b('\n'.join(lines + alarm).encode(),
                             digest_size=12).hexdigest()
    # The stamps change with every save: they stay out of the digest.
    lines.insert(1, f'DTSTAMP:{_stamp(item.updated_at)}')
    lines.append(f'LAST-MODIFIED:{_stamp(item.updated_at)}')
    if item.kind == TASK and item.done:
        lines.append(f'COMPLETED:{_stamp(item.updated_at)}')
    text = '\r\n'.join([f'BEGIN:{name}', *(fold(line) for line in lines),
                        *(fold(line) for line in alarm), f'END:{name}'])
    kind = TASK if item.kind == TASK else EVENT
    return Entry(f'{PREFIX}{item.uuid}', kind, text, digest)


def reminder_setting(db: Database) -> int | None:
    """Minutes before events that the calendar reminds (None: never)."""
    try:
        return int(db.get_setting('calendar_reminder'))
    except ValueError:
        return None


def entries(db: Database) -> dict[str, Entry]:
    """Every entry Carnet's agenda gives, by UID."""
    found = {}
    reminder = reminder_setting(db)
    for project in db.list_projects():
        for item in db.agenda(project.id):
            made = entry(item, project.title, reminder)
            if made is not None:
                found[made.uid] = made
    return found


def fingerprint(found: dict[str, Entry]) -> str:
    """A digest of all the entries: unchanged, nothing to copy."""
    digest = hashlib.blake2b(digest_size=16)
    for uid in sorted(found):
        digest.update(f'{uid}={found[uid].digest};'.encode())
    return digest.hexdigest()


@dataclass
class Plan:
    """What to do in one calendar or task list."""

    create: list[Entry]
    modify: list[Entry]
    remove: list[str]

    def __bool__(self) -> bool:
        return bool(self.create or self.modify or self.remove)


def plan(wanted: dict[str, Entry], present: dict[str, str]) -> Plan:
    """Compare the wanted entries with those of a calendar.

    `present` maps the UID of each entry copied by Carnet that the
    calendar holds to its X-CARNET-HASH ('' if it lost it).
    """
    create, modify = [], []
    for uid in sorted(wanted):
        if uid not in present:
            create.append(wanted[uid])
        elif present[uid] != wanted[uid].digest:
            modify.append(wanted[uid])
    remove = sorted(uid for uid in present
                    if uid.startswith(PREFIX) and uid not in wanted)
    return Plan(create, modify, remove)
