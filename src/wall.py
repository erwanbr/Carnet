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
of a chapter, in Markdown, is for the PDF offered to editors. Two prints
with the same "pair" are shown side by side. What the wall is prepared
for (`Goal`) is in the first chapter: an older Carnet still reads the wall.
A chapter is kept tidy unless it says "tidy": false; the "hand" of a piece
is where it had been put before.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from uuid import uuid4

from .db import Clip
from .textutils import fold

PRINT, QUOTE, SLIP = 'photo', 'quote', 'slip'
KINDS = (PRINT, QUOTE, SLIP)
BAND = 210              # the height of a chapter
LEFT = 180              # its title, on the left
GAP = 18
PAIR_GAP = 8            # between the two prints of a pair
PILE_GAP = 12           # between two papers, one under the other
WIDEST, NARROWEST = 480, 70
FARTHEST = 20_000
LONGEST_TEXT = 20_000
WIDTHS = {PRINT: 210, QUOTE: 230, SLIP: 180}


GOAL_LIMITS = {'least': 999, 'most': 999, 'longest': 20_000,
               'megabytes': 9_999}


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
    pair: str = ''              # of a print, shown beside the other one
    doubt: bool = False         # a print that does not fit, once read
    hand: tuple[float, float] | None = None     # its place before `tidy`

    def as_dict(self) -> dict:
        data = {'kind': self.kind, 'x': round(self.x), 'y': round(self.y),
                'w': round(self.w)}
        if self.hand is not None:
            data['hand'] = [round(place) for place in self.hand]
        if self.kind != SLIP:
            data['media'] = self.media
        if self.kind != PRINT:
            data['text'] = self.text
        if self.kind == PRINT and self.pair:
            data['pair'] = self.pair
        if self.kind == PRINT and self.doubt:
            data['doubt'] = True
        if self.kind == QUOTE:
            data.update(who=self.who, start=self.start, end=self.end)
        return data


@dataclass
class Chapter:
    title: str = ''
    pieces: list[Piece] = field(default_factory=list)
    text: str = ''              # Markdown of Carnet's rich text
    tidy: bool = True           # laid out by Carnet, in the same order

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


@dataclass
class Goal:
    """What a wall is prepared for: a contest, a festival, a magazine…
    0: no limit."""

    name: str = ''
    least: int = 0              # photos
    most: int = 0
    longest: int = 0            # pixels, of the files delivered
    megabytes: int = 0          # of all of them together

    def __bool__(self) -> bool:
        return bool(self.name or self.least or self.most or self.longest
                    or self.megabytes)

    def fits(self, count: int) -> bool:
        return count >= self.least and (not self.most or count <= self.most)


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
        if 'tidy' not in entry:     # laid out by hand, until now
            for piece in chapter.pieces:
                piece.hand = piece.x, piece.y
        chapters.append(chapter)
    return chapters


def goal(text: str) -> Goal:
    """What the wall of this content is prepared for."""
    try:
        kept = json.loads(text or '[]')[0]['for']
    except (ValueError, LookupError, TypeError):
        return Goal()
    if not isinstance(kept, dict):
        return Goal()
    name = kept.get('name')
    return Goal(name[:200] if isinstance(name, str) else '',
                *(int(_number(kept.get(key), 0, most, 0))
                  for key, most in GOAL_LIMITS.items()))


def _piece(item) -> Piece | None:
    if not isinstance(item, dict) or item.get('kind') not in KINDS:
        return None
    kind = item['kind']
    texts = {name: value if isinstance(value := item.get(name), str) else ''
             for name in ('media', 'text', 'who', 'pair')}
    piece = Piece(kind, _number(item.get('x'), LEFT, FARTHEST, LEFT),
                  _number(item.get('y'), 0, BAND, GAP),
                  _number(item.get('w'), NARROWEST, WIDEST, WIDTHS[kind]),
                  texts['media'][:64], texts['text'][:4000],
                  texts['who'][:200])
    hand = item.get('hand')
    if isinstance(hand, list) and len(hand) == 2:
        piece.hand = (_number(hand[0], LEFT, FARTHEST, LEFT),
                      _number(hand[1], 0, BAND, GAP))
    if kind == PRINT:
        piece.pair = texts['pair'][:64]
        piece.doubt = item.get('doubt') is True
    if kind == QUOTE:
        piece.start = int(_number(item.get('start'), 0, 1e10, 0))
        piece.end = int(_number(item.get('end'), 0, 1e10, 0))
        if not piece.text or not piece.media or piece.end <= piece.start:
            return None
    if (kind == PRINT and not piece.media) or \
            (kind == SLIP and not piece.text.strip()):
        return None
    return piece


def dump(chapters: list[Chapter], prepared: Goal | None = None) -> str:
    data = [{'title': c.title, **({'text': c.text} if c.text else {}),
             'tidy': c.tidy, 'items': [p.as_dict() for p in c.pieces]}
            for c in chapters]
    if prepared and data:
        data[0]['for'] = asdict(prepared)
    return json.dumps(data, ensure_ascii=False)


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


def _piles(chapter: Chapter, height: Callable[[Piece], float]
           ) -> list[list[Piece]]:
    """What is side by side in a tidy chapter: a print, or the papers
    of a kind that follow each other, while they fit one under the
    other."""
    piles: list[list[Piece]] = []
    for piece in chapter.ordered():
        last = piles[-1] if piles else []
        if last and piece.kind != PRINT and last[0].kind == piece.kind and \
                sum(height(p) + PILE_GAP for p in last) + height(piece) \
                <= BAND - 2 * PILE_GAP:
            last.append(piece)
        else:
            piles.append([piece])
    return piles


def tidy(chapter: Chapter, height: Callable[[Piece], float]) -> None:
    """The pieces of a chapter side by side, in the same order, halfway
    up; short papers one under the other."""
    x = LEFT
    before = None
    for pile in _piles(chapter, height):
        if before is not None:
            x += PAIR_GAP if pile[0].pair and \
                pile[0].pair == before.pair else GAP
        heights = [height(piece) for piece in pile]
        y = max(0, (BAND - sum(heights) - PILE_GAP * (len(pile) - 1)) / 2)
        for piece, tall in zip(pile, heights):
            piece.x, piece.y = x, y
            y += tall + PILE_GAP
        x += max(piece.w for piece in pile)
        before = pile[0]


def drop(chapter: Chapter, piece: Piece, x: float) -> None:
    """Put a piece in a chapter where it is let go (`x`, its left, may be
    before the first place). In a tidy one its place in the order is what
    counts: over a paper, a paper goes above or under it."""
    others = chapter.pieces
    piece.x = min(FARTHEST, max(LEFT, x))
    if chapter.tidy:
        piece.hand = None
        under = next((p for p in others if PRINT not in (p.kind, piece.kind)
                      and p.x <= x + piece.w / 2 <= p.x + p.w), None)
        if under is not None:
            piece.x = under.x
        elif x <= LEFT:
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
        if piece.kind == PRINT:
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
    or a print (two, of a pair) with the sentences that follow it."""

    chapter: int
    text: str = ''
    prints: list[Piece] = field(default_factory=list)
    quotes: list[Piece] = field(default_factory=list)


def steps(chapters: list[Chapter]) -> list[Step]:
    found = []
    for index, chapter in enumerate(chapters):
        if chapter.text.strip():
            found.append(Step(index, chapter.text))
        step = None
        for piece in chapter.ordered():
            if piece.kind == PRINT:
                if step is not None and len(step.prints) == 1 and \
                        piece.pair and step.prints[0].pair == piece.pair:
                    step.prints.append(piece)
                    continue
                step = Step(index, prints=[piece])
                found.append(step)
            elif piece.kind == QUOTE:
                if step is None:
                    step = Step(index)
                    found.append(step)
                step.quotes.append(piece)
    return found


def names_someone(text: str, names: list[str]) -> bool:
    """Whether a sentence says the name of one of these people, whole or
    in part."""
    words = set(re.findall(r'\w+', fold(text)))
    return any(len(part) > 2 and part in words
               for name in names for part in re.findall(r'\w+', fold(name)))
