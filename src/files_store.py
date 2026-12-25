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

from . import roles
from .db import Database, Project, StoredFile


def add_file(db: Database, project: Project, source: Path, role: str,
             name: str = '', tags: list[str] | None = None) -> StoredFile:
    """Copy `source` into the project, in its folder of that `role`
    (see `roles`)."""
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
        None, project.id, roles.folder_for(db, project, role), name,
        stored_name, source.name, mime, source.stat().st_size,
        tags=list(tags or [])))
