# roles.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What the folders and notes Carnet makes itself are for.

The folder "GPS Tracks", the note "Voice memos" of a day… are found by
their role, never by their name: the name is translated (another
language here, or on the other computer) and may be renamed. Those
made before roles existed are found by their name, English or
translated, and get their role then. This module does not import GTK.
"""

from __future__ import annotations

from gettext import gettext as _

from .db import Database, Folder, Note, Project


def N_(message: str) -> str:  # noqa: N802 - marked for translation only
    return message


GPS = 'gps'
VOICE = 'voice'
DOCUMENTS = 'documents'
RECEIPTS = 'receipts'
CONVERSATIONS = 'conversations'

FOLDERS = {GPS: N_('GPS Tracks'), VOICE: N_('Voice memos'),
           DOCUMENTS: N_('Documents'), RECEIPTS: N_('Receipts')}
NOTES = {VOICE: N_('Voice memos'), CONVERSATIONS: N_('Conversations')}
QUOTES = N_('Quotes — %s')


def folder_name(role: str) -> str:
    """The name a folder of this role is given (in this language)."""
    return _(FOLDERS[role])


def note_title(role: str) -> str:
    """The title a note of this role is given (in this language)."""
    return _(NOTES[role])


def quotes_role(media_uuid: str) -> str:
    """The role of the note of quotes of a recording."""
    return f'quotes:{media_uuid}'


def quotes_titles(file_name: str) -> tuple[str, str]:
    """The title of the note of quotes of a recording (in this language),
    and the English one notes had before roles."""
    return _(QUOTES) % file_name, QUOTES % file_name


def _titles(role: str) -> set[str]:
    """The names a folder or note of this role had before roles."""
    english = FOLDERS.get(role) or NOTES.get(role) or ''
    return {english.casefold(), _(english).casefold()} if english else set()


def _folders(db: Database, project_id: int, role: str) -> list[Folder]:
    """The folders of this role, wherever they were moved in the tree
    (top ones first), and the top ones made before roles that had its
    name."""
    names = _titles(role)
    found = [f for f in db.folders(project_id) if f.role == role
             or not f.role and f.parent_id is None
             and f.name.casefold() in names]
    found.sort(key=lambda f: (f.role != role, f.parent_id is not None))
    return found


def folder_ids(db: Database, project_id: int, role: str) -> set[int]:
    """The folders of a project that have this role, with every folder
    inside them."""
    ids: set[int] = set()
    for folder in _folders(db, project_id, role):
        ids.update(db.folder_descendants(folder.id))
    return ids


def folder_for(db: Database, project: Project, role: str) -> int:
    """The id of the folder of this role (even moved into another), made
    if missing."""
    found = _folders(db, project.id, role)
    if found and found[0].role == role:
        return found[0].id
    if found:                       # made before roles: it gets its own
        folder = found[0]
        folder.role = role
        # Not a change of the project (nothing to back up or send for
        # it), but the folder's, so the other computers learn its role.
        return db.save_folder(folder, touch=False, stamp=True).id
    return db.save_folder(Folder(None, project.id, None, folder_name(role),
                                 role=role)).id


def is_of(note: Note, role: str) -> bool:
    """Whether a note has this role (or, made before roles, its title)."""
    return note.role == role or not note.role and \
        note.title.casefold() in _titles(role)


def note_of(db: Database, project_id: int, day: str | None, role: str,
            titles: tuple[str, ...] = ()) -> Note | None:
    """The note of this role on that day (its role set if it was found
    by its title only, or one of `titles`; the caller saves it)."""
    titles = _titles(role) | {t.casefold() for t in titles}
    found = None
    for note in db.notes(project_id):
        if note.day != day:
            continue
        if note.role == role:
            return note
        if found is None and not note.role and \
                note.title.casefold() in titles:
            found = note
    if found is not None:
        found.role = role
    return found
