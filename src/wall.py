# wall.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A wall of prints: chapters, one band under the other, where photos are
laid out freely.

The order of the story is read from their places: the chapters from the
top, and in each its pieces from the left. This module does not import
GTK (see `wall_window`).

A wall is kept as JSON (`db.Wall.content`): [{"title", "text", "items":
[{"kind", "x", "y", "w", …}]}, …], in pixels at the normal size; the text
of a chapter, in Markdown, is for the PDF offered to editors. Two prints
with the same "pair" are shown side by side.
The wall is for photos only: the sentences and the slips of paper that the
first versions pinned are not read.
A chapter is kept tidy unless it says "tidy": false; the "hand" of a piece
is where it had been put before.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import uuid4


PRINT = 'photo'
BAND = 210              # the height of a chapter
LEFT = 180              # its title, on the left
GAP = 18
PAIR_GAP = 8            # between the two prints of a pair
WIDEST, NARROWEST = 480, 70
TALLEST, LOWEST = BAND - 20, 50     # a print, within its chapter
FARTHEST = 20_000
LONGEST_TEXT = 20_000
WIDTH = 210


@dataclass
class Piece:
    """What is pinned on the wall."""

    kind: str
    x: float = LEFT
    y: float = GAP
    w: float = WIDTH
    media: str = ''
    pair: str = ''              # shown beside the other one
    doubt: bool = False         # does not fit, once read
    hand: tuple[float, float] | None = None     # its place before `tidy`

    def as_dict(self) -> dict:
        data = {'kind': self.kind, 'x': round(self.x), 'y': round(self.y),
                'w': round(self.w)}
        if self.hand is not None:
            data['hand'] = [round(place) for place in self.hand]
        data['media'] = self.media
        if self.pair:
            data['pair'] = self.pair
        if self.doubt:
            data['doubt'] = True
        return data


@dataclass
class Chapter:
    title: str = ''
    pieces: list[Piece] = field(default_factory=list)
    text: str = ''              # Markdown of Carnet's rich text
    tidy: bool = True           # laid out by Carnet, in the same order
    tall: float = 0             # of all its photos, once chosen by hand

    def ordered(self) -> list[Piece]:
        """As one reads: from the left (then from the top); nothing
        comes between the two prints of a pair."""
        found: list[Piece] = []
        for piece in sorted(self.pieces, key=lambda p: (p.x, p.y)):
            first = next((i for i, p in enumerate(found) if piece.pair
                          and p.pair == piece.pair), None)
            found.insert(len(found) if first is None else first + 1, piece)
        return found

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
        chapter.tidy = entry.get('tidy') is not False
        if entry.get('tall'):
            chapter.tall = _number(entry['tall'], LOWEST, TALLEST, 0)
        if 'tidy' not in entry:     # laid out by hand, until now
            for piece in chapter.pieces:
                piece.hand = piece.x, piece.y
        chapters.append(chapter)
    return chapters


def _piece(item) -> Piece | None:
    if not isinstance(item, dict) or item.get('kind') != PRINT:
        return None
    media, pair = (value if isinstance(value := item.get(name), str) else ''
                   for name in ('media', 'pair'))
    if not media:
        return None
    piece = Piece(PRINT, _number(item.get('x'), LEFT, FARTHEST, LEFT),
                  _number(item.get('y'), 0, BAND, GAP),
                  _number(item.get('w'), NARROWEST, WIDEST, WIDTH),
                  media[:64], pair[:64], item.get('doubt') is True)
    hand = item.get('hand')
    if isinstance(hand, list) and len(hand) == 2:
        piece.hand = (_number(hand[0], LEFT, FARTHEST, LEFT),
                      _number(hand[1], 0, BAND, GAP))
    return piece


def only_photos(text: str) -> bool:
    """Whether a wall was kept without the papers of the first versions."""
    try:
        data = json.loads(text or '[]')
    except ValueError:
        return True
    return not any(
        isinstance(item, dict) and item.get('kind') != PRINT
        for entry in (data if isinstance(data, list) else [])
        if isinstance(entry, dict)
        for item in (entry.get('items')
                     if isinstance(entry.get('items'), list) else []))


def dump(chapters: list[Chapter]) -> str:
    data = [{'title': c.title, **({'text': c.text} if c.text else {}),
             'tidy': c.tidy, **({'tall': round(c.tall)} if c.tall else {}),
             'items': [p.as_dict() for p in c.pieces]}
            for c in chapters]
    return json.dumps(data, ensure_ascii=False)


def story(chapters: list[Chapter]) -> list[Piece]:
    """Every piece, in the order of the story."""
    return [piece for chapter in chapters for piece in chapter.ordered()]


def photos(chapters: list[Chapter]) -> list[str]:
    """The photos (uuids) in the order of the story, each once."""
    return list(dict.fromkeys(p.media for p in story(chapters)))


def places(chapters: list[Chapter]) -> dict[str, int]:
    """Photo (uuid) → the index of its chapter, the first it is in."""
    found: dict[str, int] = {}
    for index, chapter in enumerate(chapters):
        for uuid in photos([chapter]):
            found.setdefault(uuid, index)
    return found


def strips(chapter: Chapter, on_film: Callable[[Piece], bool]
           ) -> list[list[Piece]]:
    """The photos that follow each other on one strip of film: at least
    two, nothing between them. A pair keeps to itself, and what is laid
    out by hand stays where it was put."""
    found: list[list[Piece]] = []
    strip: list[Piece] = []
    for piece in chapter.ordered() if chapter.tidy else []:
        if not piece.pair and on_film(piece):
            strip.append(piece)
        else:
            found.append(strip)
            strip = []
    return [pieces for pieces in [*found, strip] if len(pieces) > 1]


def tidy(chapter: Chapter, height: Callable[[Piece], float],
         width: Callable[[Piece], float] = lambda piece: piece.w,
         on_strips: list[list[Piece]] | None = None) -> None:
    """The pieces of a chapter side by side, in the same order, halfway
    up; the photos of a strip without a gap."""
    follows = {id(piece) for strip in on_strips or [] for piece in strip[1:]}
    x = LEFT
    before = None
    for piece in chapter.ordered():
        if before is not None and id(piece) not in follows:
            x += PAIR_GAP if piece.pair and piece.pair == before.pair \
                else GAP
        piece.x, piece.y = x, max(0, (BAND - height(piece)) / 2)
        x += width(piece)
        before = piece


def drop(chapter: Chapter, piece: Piece, x: float) -> None:
    """Put a piece in a chapter where it is let go (`x`, its left, may be
    before the first place). In a tidy one its place in the order is what
    counts."""
    others = chapter.pieces
    piece.x = min(FARTHEST, max(LEFT, x))
    if chapter.tidy:
        piece.hand = None
        if x <= LEFT:
            for other in others:
                other.x += 1
    chapter.pieces = [*others, piece]


def keep_tidy(chapter: Chapter, wanted: bool) -> None:
    """Whether Carnet lays this chapter out. When it no longer does, the
    pieces go back where they had been put by hand, unless the story
    changed since."""
    chapter.tidy = wanted
    if wanted:
        for piece in chapter.pieces:
            piece.hand = piece.x, piece.y
        return
    order = chapter.ordered()
    now = [(piece.x, piece.y) for piece in order]
    if all(piece.hand for piece in order):
        for piece in order:
            piece.x, piece.y = piece.hand
        if any(a is not b for a, b in zip(order, chapter.ordered())):
            for piece, place in zip(order, now):
                piece.x, piece.y = place
    for piece in order:
        piece.hand = None


# -- pairs ------------------------------------------------------------------

def partner(chapters: list[Chapter], piece: Piece) -> Piece | None:
    """The other print of its pair."""
    return next((p for p in story(chapters) if piece.pair
                 and p.pair == piece.pair and p is not piece), None)


def join(chapters: list[Chapter], one: Piece, other: Piece) -> None:
    """Two prints side by side, where the first of them is; those that
    follow make room."""
    order = story(chapters)
    first, second = sorted((one, other), key=lambda piece: next(
        i for i, p in enumerate(order) if p is piece))
    for chapter in chapters:
        chapter.pieces = [p for p in chapter.pieces if p is not second]
    chapter = next(c for c in chapters
                   if any(p is first for p in c.pieces))
    rest = chapter.ordered()
    after = rest[next(i for i, p in enumerate(rest) if p is first) + 1:]
    first.pair = second.pair = uuid4().hex[:12]
    second.x, second.y = first.x + first.w + PAIR_GAP, first.y
    push = second.x + second.w + GAP - min(
        (p.x for p in after), default=FARTHEST)
    if push > 0:
        for piece in after:
            piece.x += push
    chapter.pieces.append(second)
    mend(chapters)


def mend(chapters: list[Chapter]) -> None:
    """Pairs that are still two prints of one chapter, side by side;
    the others are no longer pairs."""
    for chapter in chapters:
        found: dict[str, list[Piece]] = {}
        for piece in chapter.ordered():
            if piece.pair:
                found.setdefault(piece.pair, []).append(piece)
        for pieces in found.values():
            if len(pieces) != 2:
                for piece in pieces:
                    piece.pair = ''
            else:
                pieces[1].x = pieces[0].x + pieces[0].w + PAIR_GAP


# -- the story, for the PDF and to be read ----------------------------------

def ranks(chapters: list[Chapter]) -> dict[str, int]:
    """Photo (uuid) → its place among all the pieces, the first."""
    found: dict[str, int] = {}
    for rank, piece in enumerate(story(chapters)):
        found.setdefault(piece.media, rank)
    return found


def pairs(chapters: list[Chapter]) -> dict[str, str]:
    """Photo (uuid) → its pair, for those that have one."""
    first = ranks(chapters)
    return {piece.media: piece.pair
            for rank, piece in enumerate(story(chapters))
            if piece.pair and first.get(piece.media) == rank}


@dataclass
class Step:
    """What is seen at once when the wall is read: the text of a chapter,
    or a print (two, of a pair)."""

    chapter: int
    text: str = ''
    prints: list[Piece] = field(default_factory=list)


def steps(chapters: list[Chapter]) -> list[Step]:
    found = []
    for index, chapter in enumerate(chapters):
        if chapter.text.strip():
            found.append(Step(index, chapter.text))
        step = None
        for piece in chapter.ordered():
            if step is not None and len(step.prints) == 1 and \
                    piece.pair and step.prints[0].pair == piece.pair:
                step.prints.append(piece)
                continue
            step = Step(index, prints=[piece])
            found.append(step)
    return found
