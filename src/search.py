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

_TOKEN_RE = re.compile(r'#"[^"]*"|"[^"]*"|\S+')


def status_label(status: str) -> str:
    """The translated name of a project status ('' when undated)."""
    labels = {
        IN_PROGRESS: _('In Progress'),
        UPCOMING: _('Upcoming'),
        FINISHED: _('Finished'),
    }
    return labels.get(status, '')


def parse_query(text: str) -> list[tuple[str, str]]:
    """Split a search into (kind, folded value) tokens.

    Kinds: 'text' (anywhere), 'tag' (part of a tag, from `#word`) and
    'tag=' (a whole tag, from `#"two words"`). Quotes keep spaces together.
    """
    tokens = []
    for match in _TOKEN_RE.finditer(text):
        raw = match.group()
        if raw.startswith('#'):
            kind = 'tag=' if raw.startswith('#"') else 'tag'
            body = raw[1:].strip('"')
        else:
            kind, body = 'text', raw.strip('"')
        value = fold(body)
        if value:
            tokens.append((kind, value))
    return tokens


@dataclass
class Searchable:
    """What a search looks at for one project."""

    text: str
    tags: list[str]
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
                   first, last)

    def matches(self, tokens: list[tuple[str, str]]) -> bool:
        return all(self._matches_token(*token) for token in tokens)

    def _matches_token(self, kind: str, value: str) -> bool:
        if kind == 'tag=':
            return value in self.tags
        if kind == 'tag':
            return any(value in tag for tag in self.tags)
        if (len(value) == 4 and value.isdigit()
                and self.first_year is not None
                and self.first_year <= int(value) <= self.last_year):
            return True
        return value in self.text
