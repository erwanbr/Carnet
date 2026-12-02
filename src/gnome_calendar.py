# gnome_calendar.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""GNOME's calendars and task lists (Evolution Data Server).

Lists the calendars and task lists of this session (local ones and those
of GNOME's online accounts) and copies Carnet's entries into one of them
(see `calendar_export`). The functions block: Carnet calls them from a
worker thread. Without the GObject introspection data of Evolution Data
Server (packages gir1.2-ecal-2.0, gir1.2-edataserver-1.2,
gir1.2-ical-3.0) `available()` is False and nothing else is called.
This module does not import GTK.
"""

from __future__ import annotations

from dataclasses import dataclass

from .calendar_export import CATEGORY, HASH_PROPERTY, PREFIX, Entry, plan

try:
    import gi
    gi.require_version('ECal', '2.0')
    gi.require_version('EDataServer', '1.2')
    gi.require_version('ICalGLib', '3.0')
    from gi.repository import ECal, EDataServer, GLib, ICalGLib
except (ImportError, ValueError):
    ECal = EDataServer = GLib = ICalGLib = None

EVENTS = 'events'
TASKS = 'tasks'
TIMEOUT = 5     # seconds: local calendars never say they are connected
LOCAL_ACCOUNT = ''                # calendars of this computer
SKIPPED_BACKENDS = {'contacts', 'weather', 'birthdays'}


class CalendarError(Exception):
    """A calendar that cannot be reached or written to."""


@dataclass
class Calendar:
    """A GNOME calendar or task list."""

    uid: str
    name: str
    account: str                # the online account or "On This Computer"
    color: str = ''


@dataclass
class Report:
    """What a copy changed in one calendar."""

    created: int = 0
    modified: int = 0
    removed: int = 0


def available() -> bool:
    """Whether Evolution Data Server can be used."""
    return ECal is not None


def _extension(kind: str) -> str:
    return (EDataServer.SOURCE_EXTENSION_TASK_LIST if kind == TASKS
            else EDataServer.SOURCE_EXTENSION_CALENDAR)


def _registry():
    try:
        return EDataServer.SourceRegistry.new_sync(None)
    except GLib.Error as error:
        raise CalendarError(error.message) from error


def calendars(kind: str) -> list[Calendar]:
    """The calendars (EVENTS) or task lists (TASKS) one can write to."""
    if not available():
        return []
    registry = _registry()
    name = _extension(kind)
    found = []
    for source in registry.list_sources(name):
        extension = source.get_extension(name)
        if not source.get_enabled() or \
                extension.get_backend_name() in SKIPPED_BACKENDS:
            continue
        account = ''
        parent = source.get_parent()
        if parent == 'local-stub':
            account = LOCAL_ACCOUNT
        elif parent:
            owner = registry.ref_source(parent)
            if owner is not None:
                account = owner.get_display_name()
        found.append(Calendar(source.get_uid(), source.get_display_name(),
                              account, extension.get_color() or ''))
    found.sort(key=lambda c: (c.account.casefold(), c.name.casefold()))
    return found


def find(name: str, kind: str) -> Calendar | None:
    """A calendar (or task list) with this name, those of online accounts
    first (they reach the phone)."""
    wanted = name.strip().casefold()
    matches = [c for c in calendars(kind) if c.name.casefold() == wanted]
    matches.sort(key=lambda c: c.account == LOCAL_ACCOUNT)
    return matches[0] if matches else None


def create(name: str, color: str) -> dict[str, str]:
    """A calendar and a task list on this computer: {EVENTS: uid, TASKS:
    uid}. (GNOME cannot create calendars in online accounts such as
    Google's: they are made on the service, then appear here.)"""
    registry = _registry()
    made = {}
    for kind in (EVENTS, TASKS):
        source = EDataServer.Source.new(None, None)
        source.set_display_name(name)
        source.set_parent('local-stub')
        extension = source.get_extension(_extension(kind))
        extension.set_backend_name('local')
        extension.set_color(color)
        try:
            registry.commit_source_sync(source, None)
        except GLib.Error as error:
            raise CalendarError(error.message) from error
        made[kind] = source.get_uid()
    return made


def appearance(uid: str, kind: str) -> tuple[str, str] | None:
    """(name, colour) of a calendar or task list, None if it is gone."""
    if not available():
        return None
    source = _registry().ref_source(uid)
    if source is None:
        return None
    color = source.get_extension(_extension(kind)).get_color() or ''
    return source.get_display_name(), color


def set_appearance(uid: str, kind: str, name: str, color: str) -> None:
    """Rename and recolour a calendar. For an online account's calendar
    this is how GNOME shows it; the service keeps its own."""
    source = _registry().ref_source(uid)
    if source is None:
        raise CalendarError('this calendar no longer exists')
    if name.strip():
        source.set_display_name(name.strip())
    if color:
        source.get_extension(_extension(kind)).set_color(color)
    try:
        source.write_sync(None)
    except GLib.Error as error:
        raise CalendarError(error.message) from error


def _connect(uid: str, kind: str):
    registry = _registry()
    source = registry.ref_source(uid)
    if source is None:
        raise CalendarError('this calendar no longer exists')
    kind_type = (ECal.ClientSourceType.TASKS if kind == TASKS
                 else ECal.ClientSourceType.EVENTS)
    try:
        client = ECal.Client.connect_sync(source, kind_type, TIMEOUT, None)
    except GLib.Error as error:
        raise CalendarError(error.message) from error
    if client.is_readonly():
        raise CalendarError(f'{source.get_display_name()} is read only')
    return client


def _hash(component) -> str:
    icalcomp = component.get_icalcomponent()
    dup = getattr(ECal, 'util_component_dup_x_property', None)
    if dup is not None:
        return dup(icalcomp, HASH_PROPERTY) or ''
    prop = icalcomp.get_first_property(ICalGLib.PropertyKind.X_PROPERTY)
    while prop is not None:
        if prop.get_x_name() == HASH_PROPERTY:
            return prop.get_x() or ''
        prop = icalcomp.get_next_property(
            ICalGLib.PropertyKind.X_PROPERTY)
    return ''


def _present(client) -> dict[str, str]:
    """UID → X-CARNET-HASH of the entries Carnet copied there."""
    try:
        result = client.get_object_list_as_comps_sync(
            f'(has-categories? "{CATEGORY}")', None)
    except GLib.Error as error:
        raise CalendarError(error.message) from error
    components = result[1] if isinstance(result, tuple) else result
    present = {}
    for component in components or []:
        uid = component.get_uid() or ''
        if uid.startswith(PREFIX):
            present[uid] = _hash(component)
    return present


def _icalcomp(made: Entry):
    icalcomp = ICalGLib.Component.new_from_string(made.component())
    if icalcomp is None:
        raise CalendarError(f'{made.uid} could not be written')
    return icalcomp


def _modify(client, made: Entry) -> None:
    client.modify_object_sync(_icalcomp(made), ECal.ObjModType.ALL,
                              ECal.OperationFlags.NONE, None)


def copy(uid: str, kind: str, wanted: dict[str, Entry]) -> Report:
    """Make the calendar `uid` hold exactly Carnet's `wanted` entries
    (among those Carnet put there; the others are left alone)."""
    client = _connect(uid, kind)
    todo = plan(wanted, _present(client))
    report = Report()
    try:
        for made in todo.create:
            try:
                client.create_object_sync(_icalcomp(made),
                                          ECal.OperationFlags.NONE, None)
            except GLib.Error:
                # Already there, without its category: replace it.
                _modify(client, made)
            report.created += 1
        for made in todo.modify:
            _modify(client, made)
            report.modified += 1
        for gone in todo.remove:
            client.remove_object_sync(gone, None, ECal.ObjModType.ALL,
                                      ECal.OperationFlags.NONE, None)
            report.removed += 1
    except GLib.Error as error:
        raise CalendarError(error.message) from error
    return report
