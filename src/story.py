# story.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""A story of Derush: what was kept in the videos and sounds, put in the
order it is told, in parts that have a title. A shot can be laid over a
voice: it is then seen without its sound. Several stories can be made
from the same rushes.

A story is kept as JSON (`db.Story.content`): [{"title", "pieces":
[{"media", "start", "end", "from": [start, end], "over": [{"media",
"start", "end"}, …]}, …]}, …], in seconds of each file. A piece has its
own start and end: made shorter here, the passage it comes from ("from")
stays as it was chosen. This module does not import GTK (see
`derush_story`)."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field

from .rushes import SHORTEST

MOST = 5000                 # pieces of a story
Place = tuple[int, int]     # (part, how many pieces are before)


@dataclass
class Shot:
    """Some seconds of a file."""

    media: str
    start: float
    end: float
    source: tuple[float, float] = (0.0, 0.0)    # the passage kept

    def __post_init__(self) -> None:
        if self.source[1] <= self.source[0]:
            self.source = self.start, self.end

    @property
    def length(self) -> float:
        return self.end - self.start


@dataclass
class Piece(Shot):
    """What plays, with its sound; `over`: the shots seen meanwhile, one
    after the other from its start."""

    over: list[Shot] = field(default_factory=list)


@dataclass
class Part:
    title: str = ''
    pieces: list[Piece] = field(default_factory=list)

    @property
    def length(self) -> float:
        return sum(piece.length for piece in self.pieces)


# -- kept ------------------------------------------------------------------

def _shot(data, cls):
    if not isinstance(data, dict):
        return None
    media = data.get('media')
    ends = [data.get('start'), data.get('end')]
    before = data.get('from')
    before = before if isinstance(before, list) and len(before) == 2 else ends
    if not isinstance(media, str) or not media or any(
            isinstance(n, bool) or not isinstance(n, (int, float))
            or not math.isfinite(n) or n < 0 for n in [*ends, *before]) or \
            ends[1] - ends[0] < SHORTEST / 2:
        return None
    return cls(media[:64], float(ends[0]), float(ends[1]),
               (float(before[0]), float(before[1])))


def parse(text: str) -> list[Part]:
    """The parts; what is not well formed is left out."""
    try:
        data = json.loads(text or '[]')
    except ValueError:
        return []
    parts, count = [], 0
    for entry in data[:MOST] if isinstance(data, list) else []:
        if not isinstance(entry, dict):
            continue
        title, rows = entry.get('title'), entry.get('pieces')
        part = Part(title[:200] if isinstance(title, str) else '')
        for row in rows if isinstance(rows, list) else []:
            piece = _shot(row, Piece)
            if piece is None or count >= MOST:
                continue
            count += 1
            over = row.get('over')
            for other in over[:100] if isinstance(over, list) else []:
                shot = _shot(other, Shot)
                if shot is not None:
                    piece.over.append(shot)
            part.pieces.append(piece)
        parts.append(part)
    return parts


def dump(parts: list[Part]) -> str:
    def told(shot: Shot) -> dict:
        data = {'media': shot.media, 'start': round(shot.start, 3),
                'end': round(shot.end, 3)}
        if shot.source != (shot.start, shot.end):
            data['from'] = [round(at, 3) for at in shot.source]
        return data
    return json.dumps([{'title': part.title, 'pieces': [
        {**told(piece), **({'over': [told(s) for s in piece.over]}
                           if piece.over else {})}
        for piece in part.pieces]} for part in parts], ensure_ascii=False)


# -- told ------------------------------------------------------------------

def pieces(parts: list[Part]) -> list[Piece]:
    return [piece for part in parts for piece in part.pieces]


def length(parts: list[Part]) -> float:
    return sum(part.length for part in parts)


def times(parts: list[Part]) -> list[tuple[float, Piece]]:
    """When each piece starts, in the story."""
    found, at = [], 0.0
    for piece in pieces(parts):
        found.append((at, piece))
        at += piece.length
    return found


def covers(piece: Piece) -> list[tuple[float, Shot]]:
    """The shots seen over a voice: (seconds after its start, what is
    seen of the shot); none goes on after the voice."""
    found, at = [], 0.0
    for shot in piece.over:
        room = piece.length - at
        if room < SHORTEST / 2:
            break
        end = min(shot.end, shot.start + room)
        found.append((at, Shot(shot.media, shot.start, end, shot.source)))
        at += end - shot.start
    return found


def used(parts: list[Part], media: str, start: float, end: float) -> bool:
    """Whether a passage is in the story, for most of it."""
    return any(
        shot.media == media and min(end, shot.source[1])
        - max(start, shot.source[0]) >= 0.5 * (end - start)
        for piece in pieces(parts) for shot in (piece, *piece.over))


# -- made ------------------------------------------------------------------

def cleaned(parts: list[Part]) -> list[Part]:
    """Without the parts that have neither title nor piece."""
    return [part for part in parts if part.title or part.pieces]


def place_of(parts: list[Part], piece: Piece) -> Place | None:
    return next(((i, j) for i, part in enumerate(parts)
                 for j, one in enumerate(part.pieces) if one is piece), None)


def add(parts: list[Part], piece: Piece, place: Place | None = None
        ) -> None:
    """At a place, else at the end."""
    if not parts:
        parts.append(Part())
    index, before = place or (len(parts) - 1, len(parts[-1].pieces))
    index = max(0, min(index, len(parts) - 1))
    parts[index].pieces.insert(before, piece)


def take_out(parts: list[Part], piece: Piece) -> None:
    for part in parts:
        part.pieces = [one for one in part.pieces if one is not piece]


def move(parts: list[Part], piece: Piece, place: Place) -> None:
    """To a place, counted while it is still where it was."""
    old = place_of(parts, piece)
    if old is None:
        return
    part, before = place
    if old[0] == part and old[1] < before:
        before -= 1
    take_out(parts, piece)
    add(parts, piece, (part, before))


def split(parts: list[Part], place: Place, title: str) -> Part:
    """A new part from there on."""
    if not parts:
        parts.append(Part())
    index, before = place
    old = parts[index]
    new = Part(title, old.pieces[before:])
    old.pieces = old.pieces[:before]
    parts.insert(index + 1, new)
    if not old.title and not old.pieces:
        parts.remove(old)
    return new


def move_part(parts: list[Part], part: Part, before: int) -> None:
    """Before another one (as they are now), with all it holds."""
    index = next(i for i, one in enumerate(parts) if one is part)
    del parts[index]
    parts.insert(before - (index < before), part)


def join(parts: list[Part], part: Part) -> None:
    """Its title goes; what it holds follows the part before."""
    index = next(i for i, one in enumerate(parts) if one is part)
    part.title = ''
    if index:
        parts[index - 1].pieces += part.pieces
        del parts[index]
