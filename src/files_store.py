# files_store.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Putting a file into a project's Files tab, in a given folder.

Receipts and GPS tracks are kept this way: they travel with backups and
synchronisation like any document. This module does not import GTK.
"""

from __future__ import annotations

import mimetypes
import shutil
from pathlib import Path

from .db import Database, Folder, Project, StoredFile


def folder_named(db: Database, project: Project, name: str) -> int:
    """The id of a top folder of the project, made if missing (whatever
    the case of its name: "GPS Tracks" is "GPS tracks")."""
    for folder in db.folders(project.id):
        if folder.parent_id is None and \
                folder.name.casefold() == name.casefold():
            return folder.id
    return db.save_folder(Folder(None, project.id, None, name)).id


def add_file(db: Database, project: Project, source: Path, folder: str,
             name: str = '', tags: list[str] | None = None) -> StoredFile:
    """Copy `source` into the project, in the folder `folder`."""
    name = name or source.name
    stored_name = db.new_stored_name(project.uuid, name)
    target = db.stored_path(stored_name)
    try:
        shutil.copyfile(source, target)
    except OSError:
        db.remove_stored([stored_name])
        raise
    mime = mimetypes.guess_type(name)[0] or ''
    return db.save_file(StoredFile(
        None, project.id, folder_named(db, project, folder), name,
        stored_name, source.name, mime, source.stat().st_size,
        tags=list(tags or [])))
