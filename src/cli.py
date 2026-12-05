# cli.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Command line interface, meant for automation (backups, sync scripts).

It never imports GTK, so it also works on a machine without a display.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import date
from gettext import gettext as _
from pathlib import Path

from .backup import BackupError, export_backup, import_backup
from .db import STATUSES, Database, Project, default_db_path
from .sync import SyncError

COMMANDS = ('list', 'show', 'export', 'import', 'sync', 'password',
            'checkin', 'guard')


class CliError(Exception):
    """A user error: reported on stderr, exit status 1."""


def _project_summary(project: Project, today: date) -> dict:
    return {
        'id': project.id,
        'uuid': project.uuid,
        'title': project.title,
        'status': project.status(today),
        'start_date': project.start_date,
        'end_date': project.end_date,
        'places': project.places,
        'tags': project.tags,
        'summary': project.summary,
        'updated_at': project.updated_at,
    }


def _dump(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def resolve_project(db: Database, reference: str) -> Project:
    """Find a project from its numeric id or its (partial) uuid."""
    if reference.isdigit():
        project = db.get_project(int(reference))
        if project is not None:
            return project
    # Not an id (or no project has it): a uuid prefix, digits only or not.
    matches = [p for p in db.list_projects()
               if reference and p.uuid.startswith(reference.lower())]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise CliError(_('ambiguous project reference: %s') % reference)
    raise CliError(_('no such project: %s') % reference)


def cmd_list(db: Database, args: argparse.Namespace) -> int:
    today = date.today()
    projects = sorted(db.list_projects(), key=lambda p: p.sort_key(today))
    if args.status:
        projects = [p for p in projects if p.status(today) == args.status]
    if args.json:
        _dump([_project_summary(p, today) for p in projects])
        return 0
    for project in projects:
        print(f'{project.id}\t{project.status(today)}\t'
              f'{project.period or "-"}\t{project.title}')
    return 0


def cmd_show(db: Database, args: argparse.Namespace) -> int:
    project = resolve_project(db, args.project)
    data = _project_summary(project, date.today())
    data['people'] = [dict(row) for row in db.project_people(project.id)]
    _dump(data)
    return 0


def cmd_export(db: Database, args: argparse.Namespace) -> int:
    ids = None
    if args.project:
        ids = [resolve_project(db, ref).id for ref in args.project]
    default_name = f'carnet-backup-{date.today().isoformat()}.zip'
    dest = Path(args.output or default_name)
    count = export_backup(db, dest, ids)
    print(dest)
    print(_('%d project(s) exported') % count, file=sys.stderr)
    return 0


def cmd_import(db: Database, args: argparse.Namespace) -> int:
    result = import_backup(db, args.file, overwrite=args.overwrite)
    counts = {'created': result.created, 'updated': result.updated,
              'skipped': result.skipped}
    print(_('created: %(created)d, updated: %(updated)d, '
            'unchanged: %(skipped)d') % counts)
    for what in result.left_out:
        print(_('left out (not a valid record): %s') % what,
              file=sys.stderr)
    return 0


def _sync_server(db: Database):
    """The server the computers synchronise through, and its keys
    (passphrase from the keyring or CARNET_PASSPHRASE)."""
    from . import cloud
    from .cloud import CloudError
    from .cloud_service import lookup_passphrase
    from .sync_service import sync_destination
    destination = sync_destination(db)
    if destination is None:
        raise CliError(_('no server to synchronise through: choose one in '
                         'Preferences › Cloud'))
    keys = None
    if destination.encrypt:
        passphrase = (os.environ.get('CARNET_PASSPHRASE')
                      or lookup_passphrase(destination))
        if not passphrase:
            raise CliError(_('the passphrase of this server is neither in '
                             'the keyring nor in CARNET_PASSPHRASE'))
        try:
            keys = cloud.open_keys(destination, passphrase)
        except CloudError as error:
            raise CliError(str(error)) from error
    return destination, keys


def cmd_checkin(db: Database, args: argparse.Namespace) -> int:
    from . import checkin
    from .cloud import CloudError
    from .sync import device_id, device_name
    destination, keys = _sync_server(db)
    try:
        if args.stop:
            checkin.stop(destination, keys, device_id(db), device_name(db))
            print(_('check-ins stopped'))
            return 0
        said = checkin.safe(destination, keys, device_id(db),
                            device_name(db), args.hours)
    except CloudError as error:
        raise CliError(str(error)) from error
    print(_('next check-in before %s')
          % checkin.parse(said.until).astimezone().strftime('%x %H:%M'))
    return 0


def cmd_guard(db: Database, args: argparse.Namespace) -> int:
    from . import checkin
    from .cloud import CloudError
    from .sync import device_id
    destination, keys = _sync_server(db)
    try:
        alerted = checkin.guard(db, destination, keys, device_id(db))
    except (CloudError, OSError) as error:
        raise CliError(str(error)) from error
    for said in alerted:
        print(_('alert sent: %s') % checkin.alert_text(said)[0])
    return 0


def cmd_sync(db: Database, args: argparse.Namespace) -> int:
    # Imported here: GIO and the keyring, never GTK.
    from .cloud import CloudError
    from .cloud_service import lookup_passphrase
    from .sync_service import (adopt_shared_folder, sync_destination,
                               synchronise)
    if args.folder:
        db.set_setting('sync_destination', '')
        db.set_setting('sync_folder', str(Path(args.folder).resolve()))
    adopt_shared_folder(db)
    destination = sync_destination(db)
    if destination is None:
        raise CliError(_('no server to synchronise through: choose one in '
                         'Preferences › Cloud, or give --folder'))
    passphrase = ''
    if destination.encrypt:
        passphrase = (os.environ.get('CARNET_PASSPHRASE')
                      or lookup_passphrase(destination))
        if not passphrase:
            raise CliError(_('the passphrase of this server is neither in '
                             'the keyring nor in CARNET_PASSPHRASE'))
    try:
        report = synchronise(db, destination, passphrase)
    except CloudError as error:
        raise CliError(str(error)) from error
    for error in report.errors:
        print(f'carnet: warning: {error}', file=sys.stderr)
    changed = len(report.projects_changed - {''})
    print(_('projects changed: %(changed)d, deleted: %(deleted)d, '
            'conflicts: %(conflicts)d, waiting files: %(waiting)d') % {
        'changed': changed, 'deleted': len(report.deleted_projects),
        'conflicts': report.conflicts, 'waiting': report.waiting})
    for device in report.devices:
        print(f'{device.name}\t{device.id[:8]}\t{device.written_at}')
    return 0


def cmd_password(db: Database, args: argparse.Namespace) -> int:
    if args.remove:
        db.set_setting('lock_hash', '')
        print(_('Carnet no longer asks for a password'))
    else:
        print(_('Carnet asks for a password') if db.get_setting('lock_hash')
              else _('Carnet does not ask for a password'))
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        '--db', metavar='PATH',
        help=_('database file (default: %s)') % default_db_path())

    parser = argparse.ArgumentParser(
        prog='carnet',
        description=_('Carnet command line, for automation. Run without '
                      'a command to start the graphical application.'))
    commands = parser.add_subparsers(dest='command', required=True)

    sub = commands.add_parser('list', parents=[common],
                              help=_('list the projects'))
    sub.add_argument('--status', choices=STATUSES,
                     help=_('only projects with this status'))
    sub.add_argument('--json', action='store_true',
                     help=_('machine readable output'))
    sub.set_defaults(func=cmd_list)

    sub = commands.add_parser('show', parents=[common],
                              help=_('show one project as JSON'))
    sub.add_argument('project', help=_('project id or uuid (prefix)'))
    sub.set_defaults(func=cmd_show)

    sub = commands.add_parser('export', parents=[common],
                              help=_('write a backup archive'))
    sub.add_argument('-o', '--output', metavar='FILE',
                     help=_('archive to write (default: '
                            'carnet-backup-DATE.zip)'))
    sub.add_argument('-p', '--project', action='append', metavar='PROJECT',
                     help=_('export only this project (repeatable)'))
    sub.set_defaults(func=cmd_export)

    sub = commands.add_parser('import', parents=[common],
                              help=_('merge a backup archive'))
    sub.add_argument('file', help=_('archive to import'))
    sub.add_argument('--overwrite', action='store_true',
                     help=_('replace projects even if the archive is older'))
    sub.set_defaults(func=cmd_import)

    sub = commands.add_parser(
        'sync', parents=[common],
        help=_('synchronise with the other computers through the server '
               'chosen in Preferences › Cloud'))
    sub.add_argument('--folder', metavar='DIR',
                     help=_('synchronise through this folder instead (and '
                            'remember it)'))
    sub.set_defaults(func=cmd_sync)

    sub = commands.add_parser(
        'checkin', parents=[common],
        help=_("say \"I'm safe\": the next check-in is due within "
               "--hours"))
    sub.add_argument('--hours', type=int, default=24,
                     help=_('hours until the next check-in (default 24)'))
    sub.add_argument('--stop', action='store_true',
                     help=_('back home: no more check-ins'))
    sub.set_defaults(func=cmd_checkin)

    sub = commands.add_parser(
        'guard', parents=[common],
        help=_('alert (ntfy) when a check-in of another computer did not '
               'come; run by a systemd timer'))
    sub.set_defaults(func=cmd_guard)

    sub = commands.add_parser(
        'password', parents=[common],
        help=_('whether Carnet asks for a password; remove a forgotten one'))
    sub.add_argument('--remove', action='store_true',
                     help=_('stop asking for the password'))
    sub.set_defaults(func=cmd_password)
    return parser


def main(argv: list[str]) -> int:
    """Run the command line; returns the process exit status."""
    args = build_parser().parse_args(argv)
    try:
        db = Database(args.db or default_db_path())
    except (OSError, sqlite3.Error) as error:
        print(f'carnet: error: {error}', file=sys.stderr)
        return 1
    try:
        return args.func(db, args)
    except (CliError, BackupError, SyncError, OSError,
            sqlite3.Error) as error:
        print(f'carnet: error: {error}', file=sys.stderr)
        return 1
    finally:
        db.close()
