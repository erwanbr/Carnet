# stops.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The stops of a day: the places where several media were taken, one
beside the other. Only the positions of the media count, never the GPS
track. No interface here."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

from .geonames import distance_km

NEAR_KM = 0.15          # media this close were taken at one place


@dataclass
class Stop:
    """Media (anything with a `media`) taken at one place, by time."""

    latitude: float
    longitude: float
    items: list = field(default_factory=list)

    @property
    def hours(self) -> tuple[str, str]:
        """'HH:MM' of the first and of the last media ('' unknown)."""
        known = [i.media.captured_at[11:16] for i in self.items
                 if len(i.media.captured_at or '') >= 16]
        return (min(known), max(known)) if known else ('', '')

    @property
    def place(self) -> str:
        """The place most of its media are said to be at."""
        named = Counter(i.media.place for i in self.items if i.media.place)
        return named.most_common(1)[0][0] if named else ''

    def add(self, item) -> None:
        count = len(self.items)
        self.latitude = (self.latitude * count
                         + item.media.latitude) / (count + 1)
        self.longitude = (self.longitude * count
                          + item.media.longitude) / (count + 1)
        self.items.append(item)


def find_stops(items: Iterable, near_km: float = NEAR_KM
               ) -> tuple[list[Stop], list]:
    """(the stops, by the hour of their first media; the media taken
    alone somewhere). A place come back to is one stop: the first time
    counts. `near_km`: further apart, on a map seen from afar."""
    ordered = sorted((i for i in items if i.media.latitude is not None
                      and i.media.longitude is not None),
                     key=lambda i: i.media.captured_at or '~')
    # Squares as wide as near_km: a place near is in one of the nine
    # around, whatever the number of media.
    high = near_km / 111.0
    squares: dict[tuple[int, int], list[Stop]] = {}
    found: list[Stop] = []
    for item in ordered:
        lat, lon = item.media.latitude, item.media.longitude
        row = math.floor(lat / high)
        # The same all along a degree, that the squares be in columns.
        wide = high / max(0.01, math.cos(math.radians(math.floor(lat))))
        column = math.floor(lon / wide)
        around = [s for r in (row - 1, row, row + 1)
                  for c in (column - 1, column, column + 1)
                  for s in squares.get((r, c), ())]
        near = [(distance_km(lat, lon, s.latitude, s.longitude), n)
                for n, s in enumerate(around)]
        best = min(near, default=None)
        if best is not None and best[0] <= near_km:
            around[best[1]].add(item)
            continue
        stop = Stop(lat, lon, [item])
        squares.setdefault((row, column), []).append(stop)
        found.append(stop)
    return ([s for s in found if len(s.items) > 1],
            [s.items[0] for s in found if len(s.items) == 1])
