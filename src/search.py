# search.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Searching projects: query parsing and what a query is matched against."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from gettext import gettext as _

from .db import FINISHED, IN_PROGRESS, UPCOMING, Project
from .textutils import fold

_TOKEN_RE = re.compile(r'[#@]"[^"]*"|"[^"]*"|\S+')

# Prefix -> token kind: '#' searches tags, '@' searches places.
_PREFIXES = {'#': 'tag', '@': 'place'}


def status_label(status: str) -> str:
    """The translated name of a project status ('' when undated)."""
    labels = {
        IN_PROGRESS: _('In progress'),
        UPCOMING: _('Upcoming'),
        FINISHED: _('Finished'),
    }
    return labels.get(status, '')


def parse_query(text: str) -> list[tuple[str, str]]:
    """Split a search into (kind, folded value) tokens.

    Kinds: 'text' (anywhere), 'tag' (part of a tag, from `#word`),
    'tag=' (a whole tag, from `#"two words"`), and likewise 'place' and
    'place=' from `@word` and `@"two words"`. Quotes keep spaces together.
    """
    tokens = []
    for match in _TOKEN_RE.finditer(text):
        raw = match.group()
        if raw[0] in _PREFIXES:
            kind = _PREFIXES[raw[0]]
            if raw[1:2] == '"':
                kind += '='
            body = raw[1:].strip('"')
        else:
            kind, body = 'text', raw.strip('"')
        value = fold(body)
        if value:
            tokens.append((kind, value))
    return tokens


def split_terms(text: str, final: bool = False) -> tuple[list[str], str]:
    """Split typed text into finished search terms and what is left.

    Terms are finished once followed by a space, or when `final` (the
    user pressed Enter, which also closes an open quote). A term still
    inside quotes is never split. Terms that search nothing, like a lone
    `#`, are dropped.
    """
    if text.count('"') % 2:
        if not final:
            return [], text
        text += '"'
    if not final and not text[-1:].isspace():
        return [], text
    terms = [match.group() for match in _TOKEN_RE.finditer(text)]
    return [term for term in terms if parse_query(term)], ''


def term_for(kind: str, name: str) -> str:
    """The search term matching exactly one tag or place name."""
    prefix = {'tag': '#', 'place': '@'}[kind]
    name = name.replace('"', '')
    return f'{prefix}"{name}"'


def describe_term(term: str) -> tuple[str, str]:
    """(kind family, label) to show a search term: 'tag', 'place' or 'text'.

    The label drops the quotes and, for places, the `@` (an icon shows
    it instead).
    """
    tokens = parse_query(term)
    family = tokens[0][0].rstrip('=') if tokens else 'text'
    body = term.replace('"', '')
    if family == 'place':
        body = body[1:]
    return family, body


@dataclass
class Searchable:
    """What a search looks at for one project."""

    text: str
    tags: list[str]
    places: list[str]
    first_year: int | None
    last_year: int | None

    @classmethod
    def from_project(cls, project: Project, today: date) -> Searchable:
        status = project.status(today)
        parts = [project.title, project.summary, project.start_date or '',
                 project.end_date or '', *project.places, *project.tags,
                 status.replace('-', ' '), status_label(status)]
        for iso in (project.start_date, project.end_date):
            if iso:   # month names, so "december 2026" works
                parts.append(date.fromisoformat(iso).strftime('%B %Y'))

        first = last = None
        if project.start_date:
            first = last = int(project.start_date[:4])
            if project.end_date:
                last = int(project.end_date[:4])
            elif status == IN_PROGRESS:
                last = max(first, today.year)
        return cls(fold(' '.join(parts)), [fold(t) for t in project.tags],
                   [fold(p) for p in project.places], first, last)

    def matches(self, tokens: list[tuple[str, str]]) -> bool:
        return all(self._matches_token(*token) for token in tokens)

    def _matches_token(self, kind: str, value: str) -> bool:
        if kind in ('tag=', 'place='):
            names = self.tags if kind == 'tag=' else self.places
            return value in names
        if kind in ('tag', 'place'):
            names = self.tags if kind == 'tag' else self.places
            return any(value in name for name in names)
        if (len(value) == 4 and value.isdigit()
                and self.first_year is not None
                and self.first_year <= int(value) <= self.last_year):
            return True
        return value in self.text
