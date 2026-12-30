# day_report.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What a day of the reportage gave: shown on the dashboard above the
day's agenda (see `day_report_ui`).

Photos taken, kept (rated enough to be delivered) and rejected; videos
and sounds and how long; the best photos (`pick`: the best rated, one
per burst, sharp, the latest first and half an hour apart); the people
met and the places seen in them; what was spent; the notes of the day;
the kilometres of the GPS track; the interviews transcribed; spending
by category. This module does not import GTK.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import culling, geo
from .db import AUDIO, EXPENSE, PHOTO, REJECTED, VIDEO


@dataclass
class DayReport:
    photos: int = 0
    veiled: int = 0             # of them, kept out of the best
    kept: int = 0
    rejected: int = 0
    videos: int = 0
    video_seconds: float = 0.0
    sounds: int = 0
    sound_seconds: float = 0.0
    best: list = field(default_factory=list)            # Media
    people: list[str] = field(default_factory=list)
    people_ids: list[int] = field(default_factory=list)
    places: list[str] = field(default_factory=list)
    spent: dict[str, int] = field(default_factory=dict)  # currency: cents
    # (category, cents) in the currency most spent, the largest first
    by_category: list[tuple[str, int]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    note_uuids: list[str] = field(default_factory=list)
    km: float = 0.0
    transcribed: int = 0

    @property
    def empty(self) -> bool:
        return not (self.photos or self.videos or self.sounds or
                    self.spent or self.notes or self.km >= 0.1)


JITTER_KM = 0.05        # a GPS standing still wanders that much


def _distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Kilometres between two places (haversine)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + \
        math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))


def length_km(points: list[tuple[float, float]]) -> float:
    """The length of a track. A move counts once it is JITTER_KM away
    from the last place counted: standing still, the GPS wanders a few
    metres around, which would add up over a day."""
    if not points:
        return 0.0
    total = 0.0
    last = points[0]
    for point in points[1:]:
        step = _distance(*last, *point)
        if step >= JITTER_KM:
            total += step
            last = point
    return total + _distance(*last, *points[-1])     # the last metres


def _rank(media) -> float:
    """How well a photo was rated: its stars, a colour label alone
    counting as a choice."""
    if media.rating > 0:
        return float(media.rating)
    return 0.5 if media.label else 0.0


# Two photos shown for a day are taken at least this far apart.
APART = timedelta(minutes=30)


def _taken(media) -> datetime | None:
    try:
        return datetime.fromisoformat(media.captured_at)
    except (TypeError, ValueError):
        return None


def pick(photos: Iterable, count: int,
         scores: dict[str, float] | None = None) -> list:
    """The photos a day is shown by. Sorted by worth: the best rated
    first (a colour label alone counts as chosen), one per burst, the
    sharp before the soft. Then, from the best: the one taken the latest
    in the day first, the next ones going back in the day, each at
    least `APART` from those already taken; if the day is too short for
    that, the best left fill the places, the latest first.

    `scores`: sharpness by uuid (`culling.sharpness`), as measured; a
    photo not measured counts as sharp. With nothing rated, the photos
    of the day are all equal."""
    scores = scores or {}
    candidates = [m for m in photos
                  if m.kind == PHOTO and m.rating != REJECTED]
    runs = culling.bursts(candidates)
    soft = culling.soft(scores, runs)

    def worth(media) -> tuple[float, bool]:
        return _rank(media), media.uuid not in soft

    # One per burst: the best rated, then the sharpest, then the first.
    ones = [max(run, key=lambda m, r=run: (
        worth(m), scores.get(m.uuid, 0.0), -r.index(m))) for run in runs]
    if any(_rank(m) > 0 for m in ones):
        ones = [m for m in ones if _rank(m) > 0]   # only what was chosen
    # By worth, then the latest first.
    ones.sort(key=lambda m: (worth(m), m.captured_at, m.rel_path),
              reverse=True)
    chosen: list = []
    for media in ones:
        if len(chosen) == count:
            break
        taken = _taken(media)
        if taken is None or all(
                (other := _taken(c)) is None or abs(taken - other) >= APART
                for c in chosen):
            chosen.append(media)
    for media in ones:
        if len(chosen) == count:
            break
        if media not in chosen:
            chosen.append(media)
    return chosen


def report(day: str, media: Iterable, transactions: Iterable,
           notes: Iterable, people: dict[int, str],
           track: Iterable[tuple[datetime, float, float]] = (),
           transcribed: Iterable[str] = (), kept_from: int = 3,
           best: int = 4,
           scores: dict[str, float] | None = None,
           country_at=None) -> DayReport:
    """The report of `day` (ISO), from the project's records."""
    found = DayReport()
    done = set(transcribed)
    taken = [m for m in media if m.day == day]
    photos = [m for m in taken if m.kind == PHOTO and not m.is_note]
    found.photos = len(photos)
    found.rejected = sum(1 for m in photos if m.rating == REJECTED)
    found.kept = sum(1 for m in photos if m.rating >= kept_from)
    for item in taken:
        if item.kind == VIDEO:
            found.videos += 1
            found.video_seconds += item.duration
        elif item.kind == AUDIO:
            found.sounds += 1
            found.sound_seconds += item.duration
        if item.uuid in done:
            found.transcribed += 1
        for pid in item.people:
            name = people.get(pid)
            if name and name not in found.people:
                found.people.append(name)
                found.people_ids.append(pid)
        if item.place and item.place not in found.places:
            found.places.append(item.place)
    # A veiled photo is never put before the eyes unasked.
    found.best = pick([m for m in photos if not m.veiled], best, scores)
    found.veiled = sum(1 for m in photos if m.veiled
                       and m.rating != REJECTED)
    lines = [t for t in transactions if t.day == day and t.kind == EXPENSE]
    for line in lines:
        found.spent[line.currency] = found.spent.get(
            line.currency, 0) + line.amount
    if found.spent:
        main = max(found.spent, key=lambda c: found.spent[c])
        sums: dict[str, int] = {}
        for line in lines:
            if line.currency == main:
                sums[line.category] = sums.get(line.category, 0) + \
                    line.amount
        found.by_category = sorted(sums.items(), key=lambda kv: -kv[1])
    for note in notes:
        if note.day == day and note.title:
            found.notes.append(note.title)
            found.note_uuids.append(note.uuid)
    zones: dict = {}
    points = sorted((t, lat, lon) for t, lat, lon in track
                    if geo.local_day(t, lat, lon, zones, country_at) == day)
    found.km = length_km([(lat, lon) for _t, lat, lon in points])
    return found
