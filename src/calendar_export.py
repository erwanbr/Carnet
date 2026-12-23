# calendar_export.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The agenda of the projects as iCalendar events and tasks.

Carnet copies its agenda into a calendar and a task list of GNOME
(Evolution Data Server: local calendars and those of the online
accounts, Google, Nextcloud, Microsoft…), so that it shows in GNOME
Calendar, Evolution, on the phone. Carnet is the reference, but the day
and times of an event moved in the calendar, and a task ticked or
unticked in the list, come back to Carnet (see `changes`); the rest is
only changed in Carnet.

Every copied entry has the UID `carnet-<uuid of the item>`, the category
"Carnet" and an X-CARNET-HASH property (a digest of what Carnet wrote):
two computers copying the same agenda write the same entries, an entry
only changes when the item changes, and the entries of deleted items
(or of projects put away in border mode) are recognised and removed.
Google Tasks keeps none of the three: it gives tasks UIDs of its own and
drops the properties it does not know. A task's description, which it
keeps, therefore ends with a reference, `[carnet:<uuid>-<digest>]`
(both shortened).

The digest also tells who changed an entry. Still that of the item: the
item is as when it was copied, so what differs was changed in the
calendar. Another: the item changed since, and Carnet's version wins.
Times are floating (no time zone): ten o'clock is ten o'clock where the
reportage takes place. This module does not import GTK.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .db import EVENT, TASK, AgendaItem, Database

PREFIX = 'carnet-'
CATEGORY = 'Carnet'
HASH_PROPERTY = 'X-CARNET-HASH'
PRODUCT = '-//Carnet//Carnet//EN'
REFERENCE = re.compile(r'\[carnet:([0-9a-z]{1,12})-([0-9a-f]{8})\]')

# The start and end of an event: two days (the end excluded) when it
# lasts the whole day, else two times without a time zone.
Times = tuple[date, date]


@dataclass
class Entry:
    """What one agenda item becomes in a GNOME calendar or task list."""

    uid: str
    kind: str           # EVENT or TASK
    text: str           # VEVENT or VTODO, without its hash
    digest: str
    summary: str = ''
    description: str = ''       # without the reference of a task
    times: Times | None = None  # events
    done: bool = False          # tasks
    stamp: str = ''             # when the item last changed

    def component(self, uid: str = '') -> str:
        """The iCalendar component, its hash included; `uid` when the
        calendar gave the entry another UID."""
        lines = self.text.split('\r\n')
        if uid:
            lines[lines.index(f'UID:{self.uid}')] = f'UID:{uid}'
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


def _short(uid: str) -> str:
    """The UID of an entry as its reference has it."""
    return uid.removeprefix(PREFIX)[:12]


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
    summary = f'{title} · {project_title}'
    description = _description(item, project_title)
    times = None
    lines = [f'UID:{PREFIX}{item.uuid}',
             f'SUMMARY:{escape(summary)}',
             f'CATEGORIES:{CATEGORY}']
    if item.location.strip():
        lines.append(f'LOCATION:{escape(item.location.strip())}')
    described = len(lines)
    lines.append(f'DESCRIPTION:{escape(description)}')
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
            times = (day, day + timedelta(days=1))
            lines += [f'DTSTART;VALUE=DATE:{day:%Y%m%d}',
                      f'DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}',
                      'TRANSP:TRANSPARENT']
        else:
            end = _time(day, item.end_time)
            if end is None or end == start:
                end = start + timedelta(hours=1)
            elif end < start:           # past midnight
                end += timedelta(days=1)
            times = (start, end)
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
    uid = f'{PREFIX}{item.uuid}'
    if item.kind == TASK:
        reference = f'[carnet:{_short(uid)}-{digest[:8]}]'
        lines[described] = ('DESCRIPTION:'
                            + escape(f'{description}\n{reference}'))
    # The stamps change with every save: they stay out of the digest.
    lines.insert(1, f'DTSTAMP:{_stamp(item.updated_at)}')
    lines.append(f'LAST-MODIFIED:{_stamp(item.updated_at)}')
    if item.kind == TASK and item.done:
        lines.append(f'COMPLETED:{_stamp(item.updated_at)}')
    text = '\r\n'.join([f'BEGIN:{name}', *(fold(line) for line in lines),
                        *(fold(line) for line in alarm), f'END:{name}'])
    kind = TASK if item.kind == TASK else EVENT
    return Entry(uid, kind, text, digest, summary, description, times,
                 item.kind == TASK and item.done, _stamp(item.updated_at))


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
class Found:
    """An entry that a calendar or task list holds."""

    uid: str
    digest: str = ''            # its X-CARNET-HASH ('' if it lost it)
    summary: str = ''
    description: str = ''
    times: Times | None = None  # None: not an event Carnet can hold
    done: bool = False
    stamp: str = ''             # its LAST-MODIFIED


def _pair(wanted: dict[str, Entry],
          present: list[Found]) -> tuple[dict[str, Found], list[str]]:
    """The entry found for each wanted one, by the UID of the latter, and
    the UIDs of Carnet's entries that are not wanted (or no longer, or
    twice). What Carnet did not copy is in neither."""
    tasks = {uid: made for uid, made in wanted.items() if made.kind == TASK}
    by_reference = {_short(uid): uid for uid in tasks}
    # Copied to Google before tasks had a reference: known by their text.
    by_text = {(made.summary.strip(), made.description.strip()): uid
               for uid, made in tasks.items()}
    pairs: dict[str, Found] = {}
    unwanted = []
    # The one that says the most first: its digest, then the latest.
    for found in sorted(present, reverse=True, key=lambda f: (
            bool(_digest(f)), f.stamp, f.uid)):
        reference = REFERENCE.search(found.description)
        if found.uid.startswith(PREFIX):
            uid = found.uid
        elif reference is not None:
            uid = by_reference.get(reference[1], '')
        else:
            uid = by_text.get((found.summary.strip(),
                               found.description.strip()))
            if uid is None:
                continue
        if uid in wanted and uid not in pairs:
            pairs[uid] = found
        else:
            unwanted.append(found.uid)
    return pairs, sorted(unwanted)


def _digest(found: Found) -> str:
    """The digest an entry kept, maybe shortened ('' if none)."""
    if found.digest:
        return found.digest
    reference = REFERENCE.search(found.description)
    return reference[2] if reference is not None else ''


def _in_step(made: Entry, found: Found) -> bool:
    """Whether the item is as when this entry was written."""
    digest = _digest(found)
    return bool(digest) and made.digest.startswith(digest)


@dataclass
class Change:
    """What was changed in the calendar, to bring back to Carnet."""

    entry: Entry                # the item as it was copied
    times: Times | None = None
    done: bool | None = None

    def apply(self, item: AgendaItem) -> bool:
        """Change the item; False if that changes nothing in it."""
        before = (item.day, item.start_time, item.end_time, item.done)
        if self.done is not None:
            item.done = self.done
        if self.times is not None:
            start, end = self.times
            item.day = f'{start:%Y-%m-%d}'
            if not isinstance(start, datetime):
                item.start_time = item.end_time = None
            else:
                item.start_time = f'{start:%H:%M}'
                # Without an end, it was copied as lasting an hour.
                if item.end_time or end - start != timedelta(hours=1):
                    item.end_time = f'{end:%H:%M}'
        return before != (item.day, item.start_time, item.end_time,
                          item.done)


def _fits(times: Times | None) -> bool:
    """Whether an item can have these times: one whole day, or less than
    a day from its start to its end."""
    if times is None:
        return False
    length = times[1] - times[0]
    if isinstance(times[0], datetime):
        return timedelta(0) < length < timedelta(days=1)
    return length == timedelta(days=1)


def changes(wanted: dict[str, Entry], present: list[Found]) -> list[Change]:
    """What was changed in the calendar since Carnet wrote it there."""
    made_there = []
    pairs, _unwanted = _pair(wanted, present)
    for uid in sorted(pairs):
        made, found = wanted[uid], pairs[uid]
        if made.kind == TASK:
            # Without a digest (see `_pair`), the last change wins.
            if found.done != made.done and (
                    _in_step(made, found) if _digest(found)
                    else found.stamp > made.stamp):
                made_there.append(Change(made, done=found.done))
        elif (_in_step(made, found) and _fits(found.times)
              and found.times != made.times):
            made_there.append(Change(made, times=found.times))
    return made_there


@dataclass
class Plan:
    """What to do in one calendar or task list."""

    create: list[Entry]
    modify: list[tuple[str, Entry]]     # with its UID in the calendar
    remove: list[str]

    def __bool__(self) -> bool:
        return bool(self.create or self.modify or self.remove)


def plan(wanted: dict[str, Entry], present: list[Found]) -> Plan:
    """Compare the wanted entries with those of a calendar."""
    pairs, unwanted = _pair(wanted, present)
    create = [wanted[uid] for uid in sorted(wanted) if uid not in pairs]
    modify = [(pairs[uid].uid, wanted[uid]) for uid in sorted(pairs)
              if not _in_step(wanted[uid], pairs[uid])]
    return Plan(create, modify, unwanted)
