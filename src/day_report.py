# day_report.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What a day of the reportage gave: shown on the dashboard under the
day's agenda (see `dashboard`).

Photos taken, kept (rated enough to be delivered) and rejected; videos
and sounds and how long; the best photos; the people met and the places
seen in them; what was spent; the notes of the day; the kilometres of
the GPS track; the interviews transcribed; spending by category. This
module does not import GTK.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

from .db import AUDIO, EXPENSE, PHOTO, REJECTED, VIDEO


@dataclass
class DayReport:
    photos: int = 0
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


def _km(points: list[tuple[float, float]]) -> float:
    total = 0.0
    for (lat1, lon1), (lat2, lon2) in zip(points, points[1:]):
        p1, p2 = math.radians(lat1), math.radians(lat2)
        dp, dl = p2 - p1, math.radians(lon2 - lon1)
        a = math.sin(dp / 2) ** 2 + \
            math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        total += 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))
    return total


def report(day: str, media: Iterable, transactions: Iterable,
           notes: Iterable, people: dict[int, str],
           track: Iterable[tuple[datetime, float, float]] = (),
           transcribed: Iterable[str] = (), kept_from: int = 3,
           best: int = 4) -> DayReport:
    """The report of `day` (ISO), from the project's records."""
    found = DayReport()
    done = set(transcribed)
    taken = [m for m in media if m.day == day]
    photos = [m for m in taken if m.kind == PHOTO]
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
    rated = sorted((m for m in photos if m.rating > 0),
                   key=lambda m: (-m.rating, m.captured_at))
    found.best = rated[:best]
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
    points = sorted((t, lat, lon) for t, lat, lon in track
                    if t.astimezone().date().isoformat() == day)
    found.km = _km([(lat, lon) for _t, lat, lon in points])
    return found
