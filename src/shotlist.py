# shotlist.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The pictures a story needs, compared with what was taken.

Each shot of the list says what it wants: a kind of picture (the
category of the media), a person, a place, a moment (the golden hour,
the night), a keyword; any left empty is not asked. A shot is found
among the photos and videos not rejected that answer every criterion;
it is kept once one of them is rated for a delivery, done when ticked by
hand. The moment comes from the sun where the picture was taken (see
`sun`), else from its hour. This module does not import GTK.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

from . import sun
from .db import PHOTO, REJECTED, VIDEO
from .textutils import fold

MISSING, TAKEN, KEPT, DONE = 'missing', 'taken', 'kept', 'done'
MOMENTS = ('golden', 'night')


@dataclass
class Coverage:
    shot: object
    found: list = field(default_factory=list)       # Media
    kept: int = 0

    @property
    def state(self) -> str:
        if self.shot.done:
            return DONE
        if self.kept:
            return KEPT
        return TAKEN if self.found else MISSING


def moment_of(media) -> str:
    """'golden', 'night' or '' for when a picture was taken."""
    try:
        taken = datetime.fromisoformat(media.captured_at)
    except (TypeError, ValueError):
        return ''
    zone = sun.time_zone(media.latitude, media.longitude) \
        if media.latitude is not None and media.longitude is not None \
        else None
    if zone is not None:
        # The camera's clock is the place's: compare in its own hours.
        times = sun.sun_times(taken.date(), media.latitude,
                              media.longitude, zone)
        if times.polar:
            return 'night' if times.polar == 'night' else ''
        here = taken.replace(tzinfo=zone)
        if here < times.sunrise or here > times.sunset:
            return 'night'
        if times.golden_until is not None and (
                here <= times.golden_until or here >= times.golden_from):
            return 'golden'
        return ''
    hour = taken.hour + taken.minute / 60
    if hour < 6 or hour >= 19:
        return 'night'
    if hour < 8 or hour >= 17:
        return 'golden'
    return ''


def answers(shot, media, people: dict[str, int]) -> bool:
    """Whether a media is the shot (`people`: person uuid -> id)."""
    if media.kind not in (PHOTO, VIDEO) or media.rating == REJECTED:
        return False
    if shot.category and media.category != shot.category:
        return False
    if shot.person and people.get(shot.person) not in media.people:
        return False
    if shot.place.strip():
        words = fold(shot.place).split()
        where = fold(f'{media.place} {media.caption}')
        if not all(word in where for word in words):
            return False
    if shot.tag.strip() and fold(shot.tag.strip()) not in {
            fold(t) for t in media.tags}:
        return False
    return not shot.moment or moment_of(media) == shot.moment


def coverage(shots: Iterable, media: Iterable, people: dict[str, int],
             kept_from: int = 3) -> list[Coverage]:
    medias = list(media)
    found = []
    for shot in shots:
        matching = [m for m in medias if answers(shot, m, people)]
        matching.sort(key=lambda m: (-m.rating, m.captured_at))
        found.append(Coverage(shot, matching,
                              sum(1 for m in matching
                                  if m.rating >= kept_from)))
    return found


def missing(found: list[Coverage]) -> list[Coverage]:
    return [c for c in found if c.state == MISSING]
