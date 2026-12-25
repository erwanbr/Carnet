# search_index.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Searching everything, in every project or one, with SQLite's full text
search.

The index is a temporary table of the connection, rebuilt from the data
when it is out of date: nothing more is stored, and no migration is
needed. Accents and case are ignored; each word typed matches the start
of a word ('orpa' finds 'orpailleurs'). This module does not import GTK.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from gi.repository import GLib

from .db import Database
from .media import one_each
from .richtext import to_plain

KINDS = ('project', 'note', 'agenda', 'transaction', 'file', 'media',
         'person')
_WORD_RE = re.compile(r'\w+', re.UNICODE)
MARK_START, MARK_END = '\x02', '\x03'


@dataclass
class Hit:
    """A record matching the search."""

    kind: str
    uuid: str
    project_uuid: str
    project_title: str
    title: str
    snippet: str        # with MARK_START / MARK_END around matched words


class SearchIndex:
    """The full text index of a database (rebuilt when data changed)."""

    def __init__(self, db: Database):
        self.db = db
        self._version = None
        db.conn.execute(
            'CREATE VIRTUAL TABLE IF NOT EXISTS temp.search USING fts5('
            'kind UNINDEXED, uuid UNINDEXED, project UNINDEXED, title, '
            "body, tokenize = 'unicode61 remove_diacritics 2')")

    def _data_version(self) -> tuple:
        """Changes anywhere move one of these."""
        conn = self.db.conn
        return tuple(conn.execute(query).fetchone()[0] for query in (
            'SELECT max(updated_at) FROM projects',
            'SELECT max(deleted_at) FROM deletions',
            'SELECT count(*) FROM projects',
            'SELECT max(updated_at) FROM people',
            'SELECT count(*) FROM people'))

    def refresh(self) -> None:
        """Rebuild the index if anything changed since the last time."""
        version = self._data_version()
        if version == self._version:
            return
        rows = []
        db = self.db
        for project in db.list_projects():
            uuid = project.uuid
            rows.append(('project', uuid, uuid, project.title, ' '.join(
                [project.summary, *project.places, *project.tags])))
            people = {row['id']: row['name']
                      for row in db.project_people(project.id)}
            for note in db.notes(project.id):
                rows.append(('note', note.uuid, uuid, note.title,
                             to_plain(note.body, note.body_format)))
            for item in db.agenda(project.id):
                rows.append(('agenda', item.uuid, uuid, item.title,
                             f'{item.location} {item.details}'))
            for line in db.transactions(project.id):
                rows.append(('transaction', line.uuid, uuid, line.label,
                             f'{line.notes} {line.category}'))
            for stored in db.files(project.id):
                rows.append(('file', stored.uuid, uuid, stored.name, ' '.join(
                    [stored.original_name, *stored.tags])))
            said = {}
            for transcript in db.transcripts(project.id):
                translated = transcript.translated() or ('', [])
                said[transcript.media_uuid] = ' '.join(
                    [transcript.text, *translated[1]])
            for item in one_each(db.media(project.id)):
                name = item.rel_path.rpartition('/')[2]
                rows.append(('media', item.uuid, uuid, name, ' '.join(
                    [item.caption, item.place, item.camera, *item.tags,
                     *[people.get(p, '') for p in item.people],
                     said.get(item.uuid, '')])))
        for row in db.list_people():
            rows.append(('person', row['uuid'], '', row['name'],
                         f'{row["role"]} {row["contact"]} {row["notes"]}'))
        with db.conn:
            db.conn.execute('DELETE FROM temp.search')
            db.conn.executemany(
                'INSERT INTO temp.search (kind, uuid, project, title, body) '
                'VALUES (?, ?, ?, ?, ?)', rows)
        self._version = version

    def search(self, text: str, limit: int = 200,
               project=None) -> list[Hit]:
        """Records matching every word of `text`, best first; only those
        of `project` (and its people) when given."""
        words = _WORD_RE.findall(text)
        if not words:
            return []
        self.refresh()
        query = ' '.join(f'"{word}"*' for word in words)
        titles = {p.uuid: p.title for p in self.db.list_projects()}
        where, args = '', [query]
        if project is not None:
            people = [row['uuid']
                      for row in self.db.project_people(project.id)]
            where = (' AND (project = ? OR (kind = \'person\' AND uuid '
                     f'IN ({", ".join("?" * len(people)) or "NULL"})))')
            args += [project.uuid, *people]
        rows = self.db.conn.execute(
            'SELECT kind, uuid, project, title, '
            f"snippet(search, 4, '{MARK_START}', '{MARK_END}', '…', 12) "
            f'AS snippet FROM temp.search WHERE search MATCH ?{where} '
            'ORDER BY bm25(search, 0, 0, 0, 5.0, 1.0) LIMIT ?',
            (*args, limit))
        return [Hit(row['kind'], row['uuid'],
                    row['project'] or (project.uuid if project else ''),
                    titles.get(row['project'], ''), row['title'],
                    row['snippet']) for row in rows]


def snippet_markup(snippet: str) -> str:
    """Pango markup with the matched words in bold. (The markers are
    put back after escaping: escaping turns them into entities.)"""
    text = snippet.replace('\n', ' ')
    parts = []
    for index, piece in enumerate(text.split(MARK_START)):
        if index == 0:
            parts.append(GLib.markup_escape_text(piece))
            continue
        bold, _sep, rest = piece.partition(MARK_END)
        parts.append(f'<b>{GLib.markup_escape_text(bold)}</b>'
                     f'{GLib.markup_escape_text(rest)}')
    return ''.join(parts)
