# trash.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The projects deleted, kept a while (Projects › Deleted Projects…).

Before a project leaves this computer (deleted here, or on another
computer and so by the synchronisation), a backup of it is made beside
the database, in `trash/`, and kept `DAYS` days: a project deleted by
mistake comes back, here and on the other computers. Put away in border
mode, a project is not kept here (its vault is). This module does not
import GTK.
"""

from __future__ import annotations

import json
import sys
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .backup import DATA_FILE, BackupError, export_backup, import_backup

FOLDER = 'trash'
DAYS = 30


@dataclass
class Kept:
    """A project in the trash."""

    path: Path
    title: str
    uuid: str
    deleted_at: float       # seconds since the epoch


def folder(db) -> Path | None:
    if getattr(db, 'path', None) is None:
        return None
    return Path(db.path).parent / FOLDER


def keep(db, project) -> Path | None:
    """Keep a backup of a project about to be deleted. Never fails (a
    deletion is not held up): the path, or None."""
    where = folder(db)
    if where is None or project is None:
        return None
    target = where / f'{time.strftime("%Y%m%dT%H%M%S")}-{project.uuid}.zip'
    partial = target.with_name(f'.{target.name}.part')
    try:
        where.mkdir(parents=True, exist_ok=True)
        export_backup(db, partial, [project.id])
        partial.replace(target)
    except Exception as error:  # noqa: BLE001 - the deletion goes on
        partial.unlink(missing_ok=True)
        print(f'carnet: the deleted project was not kept: {error}',
              file=sys.stderr)
        return None
    prune(db)
    return target


def prune(db, days: int = DAYS) -> None:
    """Forget what was deleted more than `days` days ago."""
    limit = time.time() - days * 24 * 3600
    for kept in kept_projects(db):
        if kept.deleted_at < limit:
            kept.path.unlink(missing_ok=True)


def kept_projects(db) -> list[Kept]:
    """What the trash holds, the latest first."""
    where = folder(db)
    found = []
    try:
        paths = list(where.glob('*.zip')) if where is not None else []
    except OSError:
        paths = []
    for path in paths:
        try:
            with zipfile.ZipFile(path) as archive:
                data = json.loads(archive.read(DATA_FILE))
            project = data['projects'][0]
            found.append(Kept(path, str(project.get('title') or ''),
                              str(project.get('uuid') or ''),
                              path.stat().st_mtime))
        except (OSError, KeyError, IndexError, TypeError, ValueError,
                zipfile.BadZipFile):
            continue
    return sorted(found, key=lambda k: k.deleted_at, reverse=True)


def bring_back(db, source: Path, overwrite: bool = False):
    """Import a project's backup; one deleted since (here or elsewhere),
    or an older version (`overwrite`), comes back as it was kept, on
    every computer. Raises BackupError. Returns the import's result."""
    try:
        with zipfile.ZipFile(source) as archive:
            data = json.loads(archive.read(DATA_FILE))
        uuids = [str(p.get('uuid') or '') for p in data['projects']
                 if isinstance(p, dict)]
    except (OSError, KeyError, TypeError, ValueError, AttributeError,
            zipfile.BadZipFile) as error:
        raise BackupError(f'cannot read {source}: {error}') from error
    deleted = {uuid for uuid in uuids
               if uuid and db.find_project_by_uuid(uuid) is None
               and db.deleted_at(uuid)}
    result = import_backup(db, source, overwrite=overwrite)
    for uuid in uuids:
        if uuid in deleted or overwrite:
            project = db.find_project_by_uuid(uuid)
            if project is not None:
                db.renew_project(project.id)
    return result


def restore(db, kept: Kept):
    """Bring a project of the trash back, then forget it there."""
    result = bring_back(db, kept.path)
    kept.path.unlink(missing_ok=True)
    return result
