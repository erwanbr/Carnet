# wall.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A wall of prints: chapters, one band under the other, where photos,
sentences of the interviews and slips of paper are laid out freely.

The order of the story is read from their places: the chapters from the
top, and in each its pieces from the left. This module does not import
GTK (see `wall_window`).

A wall is kept as JSON (`db.Wall.content`): [{"title", "text", "items":
[{"kind", "x", "y", "w", …}]}, …], in pixels at the normal size; the text
of a chapter, in Markdown, is for the PDF offered to editors.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from .db import Clip

PRINT, QUOTE, SLIP = 'photo', 'quote', 'slip'
KINDS = (PRINT, QUOTE, SLIP)
BAND = 210              # the height of a chapter
LEFT = 180              # its title, on the left
GAP = 18
WIDEST, NARROWEST = 480, 70
FARTHEST = 20_000
LONGEST_TEXT = 20_000
WIDTHS = {PRINT: 210, QUOTE: 230, SLIP: 180}


@dataclass
class Piece:
    """What is pinned on the wall."""

    kind: str
    x: float = LEFT
    y: float = GAP
    w: float = 210
    media: str = ''             # a print, or where a sentence is said
    text: str = ''              # of a sentence, of a slip
    who: str = ''
    start: int = 0              # ms, of a sentence
    end: int = 0

    def as_dict(self) -> dict:
        data = {'kind': self.kind, 'x': round(self.x), 'y': round(self.y),
                'w': round(self.w)}
        if self.kind != SLIP:
            data['media'] = self.media
        if self.kind != PRINT:
            data['text'] = self.text
        if self.kind == QUOTE:
            data.update(who=self.who, start=self.start, end=self.end)
        return data


@dataclass
class Chapter:
    title: str = ''
    pieces: list[Piece] = field(default_factory=list)
    text: str = ''              # Markdown of Carnet's rich text

    def ordered(self) -> list[Piece]:
        """As one reads: from the left (then from the top)."""
        return sorted(self.pieces, key=lambda p: (p.x, p.y))

    def free_place(self) -> float:
        """Where the next piece goes: after the last one."""
        return max((p.x + p.w + GAP for p in self.pieces), default=LEFT)


def _number(value, low: float, high: float, default: float) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or \
            value != value:
        return default
    return min(high, max(low, float(value)))


def parse(text: str) -> list[Chapter]:
    """The chapters; what is not well formed is left out."""
    try:
        data = json.loads(text or '[]')
    except ValueError:
        return []
    chapters = []
    for entry in data if isinstance(data, list) else []:
        if not isinstance(entry, dict):
            continue
        title = entry.get('title')
        chapter = Chapter(title[:200] if isinstance(title, str) else '')
        text = entry.get('text')
        chapter.text = text[:LONGEST_TEXT] if isinstance(text, str) else ''
        items = entry.get('items')
        for item in items if isinstance(items, list) else []:
            piece = _piece(item)
            if piece is not None:
                chapter.pieces.append(piece)
        chapters.append(chapter)
    return chapters


def _piece(item) -> Piece | None:
    if not isinstance(item, dict) or item.get('kind') not in KINDS:
        return None
    kind = item['kind']
    texts = {name: value if isinstance(value := item.get(name), str) else ''
             for name in ('media', 'text', 'who')}
    piece = Piece(kind, _number(item.get('x'), LEFT, FARTHEST, LEFT),
                  _number(item.get('y'), 0, BAND, GAP),
                  _number(item.get('w'), NARROWEST, WIDEST, WIDTHS[kind]),
                  texts['media'][:64], texts['text'][:4000],
                  texts['who'][:200])
    if kind == QUOTE:
        piece.start = int(_number(item.get('start'), 0, 1e10, 0))
        piece.end = int(_number(item.get('end'), 0, 1e10, 0))
        if not piece.text or not piece.media or piece.end <= piece.start:
            return None
    if (kind == PRINT and not piece.media) or \
            (kind == SLIP and not piece.text.strip()):
        return None
    return piece


def dump(chapters: list[Chapter]) -> str:
    return json.dumps([{'title': c.title,
                        **({'text': c.text} if c.text else {}),
                        'items': [p.as_dict() for p in c.pieces]}
                       for c in chapters], ensure_ascii=False)


def story(chapters: list[Chapter]) -> list[Piece]:
    """Every piece, in the order of the story."""
    return [piece for chapter in chapters for piece in chapter.ordered()]


def photos(chapters: list[Chapter]) -> list[str]:
    """The photos (uuids) in the order of the story, each once."""
    return list(dict.fromkeys(p.media for p in story(chapters)
                              if p.kind == PRINT))


def places(chapters: list[Chapter]) -> dict[str, int]:
    """Photo (uuid) → the index of its chapter, the first it is in."""
    found: dict[str, int] = {}
    for index, chapter in enumerate(chapters):
        for uuid in photos([chapter]):
            found.setdefault(uuid, index)
    return found


def clips(chapters: list[Chapter]) -> list[Clip]:
    """The sentences in the order of the story, for a paper edit."""
    return [Clip(p.media, p.start, p.end, p.text, p.who)
            for p in story(chapters) if p.kind == QUOTE]


def tidy(chapter: Chapter) -> None:
    """The pieces of a chapter side by side, in the same order."""
    x = LEFT
    for piece in chapter.ordered():
        piece.x, piece.y = x, GAP
        x += piece.w + GAP
