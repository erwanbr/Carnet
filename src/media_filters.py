# media_filters.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""What is chosen above the media to show only some of them, and their
order. No widget here: see `media_filter_bar`.

Several values of a same key add up (Street or Portrait); the keys, the
ranges and the rest narrow each other down."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from statistics import median

from .db import REJECTED, Media
from .gear import gear_name
from .geonames import distance_km
from .media_question import Question
from .textutils import fold

CATEGORY, PEOPLE, PLACE = 'category', 'people', 'place'
CAMERA, LENS = 'camera', 'lens'
UNRATED, UNLABELLED, VEILED = 'unrated', 'unlabelled', 'veiled'
KEYS = (CATEGORY, PEOPLE, PLACE, CAMERA, LENS, UNRATED, UNLABELLED, VEILED)
NOTHING = ''                    # no category, nobody, no place
RADII = (0, 10, 50, 100)        # km around the places chosen

# -- exposure -------------------------------------------------------------

BARS = 10                       # as many as are read at a glance


@dataclass(frozen=True)
class Scale:
    """The stops of a setting: a photo goes to the nearest one."""

    name: str                   # as in `exif.read_exposure`
    stops: tuple[float, ...]

    def nearest(self, value: float) -> int:
        return min(range(len(self.stops)), key=lambda at: abs(
            math.log2(self.stops[at] / value)))


APERTURE = Scale('aperture', (1, 1.4, 2, 2.8, 4, 5.6, 8, 11, 16, 22, 32))
SHUTTER = Scale('shutter', (
    30, 15, 8, 4, 2, 1, 1 / 2, 1 / 4, 1 / 8, 1 / 15, 1 / 30, 1 / 60, 1 / 125,
    1 / 250, 1 / 500, 1 / 1000, 1 / 2000, 1 / 4000, 1 / 8000, 1 / 16000,
    1 / 32000))
ISO = Scale('iso', tuple(25 * 2 ** n for n in range(14)))
FOCAL = Scale('focal', (8, 10, 14, 20, 24, 28, 35, 50, 70, 85, 105, 135, 200,
                        300, 400, 600, 800))
SCALES = (APERTURE, SHUTTER, ISO, FOCAL)


def bars_of(scale: Scale, stops: Counter) -> list[tuple[int, int]]:
    """The bars to draw for the photos at these stops, as (first stop,
    last stop): `BARS` of them, where most photos are. The first and the
    last also hold what is beyond."""
    count = len(scale.stops)
    used = [at for at in range(count) if stops[at]]
    if not used:
        return []
    size = min(BARS, count)
    middle = (used[0] + used[-1]) / 2
    start = max(range(count - size + 1), key=lambda first: (
        sum(stops[at] for at in range(first, first + size)),
        -abs(first + (size - 1) / 2 - middle)))
    bars = [(at, at) for at in range(start, start + size)]
    if used[0] < start:
        bars[0] = (0, start)
    if used[-1] >= start + size:
        bars[-1] = (start + size - 1, count - 1)
    return bars


def click(chosen: tuple[int, int] | None,
          bar: tuple[int, int]) -> tuple[int, int] | None:
    """The range once a bar is clicked: it alone, then as far as another;
    a click inside a range starts again, one on a bar alone frees it."""
    if chosen is None:
        return bar
    if chosen == bar:
        return None
    if bar[0] < chosen[0]:
        return bar[0], chosen[1]
    if bar[1] > chosen[1]:
        return chosen[0], bar[1]
    return bar


# -- the filters ----------------------------------------------------------


def _camera(media: Media) -> str:
    return fold(gear_name(media.camera)) if media.camera else NOTHING


def _lens(media: Media) -> str:
    return fold(gear_name(media.lens)) if media.lens else NOTHING


def place_key(media: Media) -> str:
    return fold(media.place.strip())


VALUES: dict[str, Callable[[Media], Iterable]] = {
    CATEGORY: lambda m: (m.category,),
    PEOPLE: lambda m: m.people or (NOTHING,),
    PLACE: lambda m: (place_key(m),),
    CAMERA: lambda m: (_camera(m),),
    LENS: lambda m: (_lens(m),),
    UNRATED: lambda m: (m.rating,) if m.rating in (0, REJECTED) else (),
    UNLABELLED: lambda m: () if m.label else (NOTHING,),
    VEILED: lambda m: (True,) if m.veiled else (),
}


@dataclass
class Filters:
    kind: str | None = None
    rating: int = 0                     # at least (0: any)
    label: str = ''
    text: str = ''                      # a place of the day report
    chosen: dict[str, set] = field(default_factory=dict)
    radius: int = 0
    question: Question | None = None    # asked in words
    answer: set[str] = field(default_factory=set)       # uuids
    ranges: dict[str, tuple[int, int]] = field(default_factory=dict)
    # What is known of the media, for `matches`.
    stops: dict[str, dict[str, int]] = field(default_factory=dict)
    _said: dict | None = None
    centres: dict[str, tuple[float, float]] = field(default_factory=dict)

    # -- choosing ---------------------------------------------------------

    def clear(self) -> None:
        self.kind, self.rating, self.label, self.text = None, 0, '', ''
        self.chosen, self.radius, self.ranges = {}, 0, {}
        self.question, self.answer = None, set()

    def toggle(self, key: str, value) -> None:
        values = self.chosen.get(key, set()) ^ {value}
        self.choose(key, values)
        # One or the other: nothing has stars and is not rated.
        if values and key == UNRATED:
            self.rating = 0
        if values and key == UNLABELLED:
            self.label = ''

    def choose(self, key: str, values: set) -> None:
        self.chosen = {**self.chosen, key: values}
        if not values:
            del self.chosen[key]
        if PLACE not in self.chosen:
            self.radius = 0

    def set_rating(self, rating: int) -> None:
        self.rating = rating
        if rating:
            self.choose(UNRATED, set())

    def set_label(self, label: str) -> None:
        self.label = label
        if label:
            self.choose(UNLABELLED, set())

    def set_range(self, name: str, chosen: tuple[int, int] | None) -> None:
        self.ranges = {k: v for k, v in self.ranges.items() if k != name}
        if chosen is not None:
            self.ranges[name] = chosen

    @property
    def active(self) -> bool:
        return bool(self.kind or self.rating or self.label or self.text
                    or self.chosen or self.ranges or self.question)

    # -- the media --------------------------------------------------------

    def learn(self, media: list[Media],
              exposures: dict[str, dict[str, float]]) -> None:
        """Take in the media of the project, and how they were taken
        (uuid -> `exif.read_exposure`). What none of them has any more is
        no longer chosen."""
        if exposures is not self._said:     # long, for thousands of them
            self._said = exposures
            nearest = lru_cache(maxsize=None)(
                lambda scale, value: scale.nearest(value))
            self.stops = {
                uuid: {scale.name: nearest(scale, said[scale.name])
                       for scale in SCALES if said.get(scale.name, 0) > 0}
                for uuid, said in exposures.items()}
        spots: dict[str, list[tuple[float, float]]] = {}
        for one in media:
            if one.latitude is not None and one.longitude is not None and \
                    one.place.strip():
                spots.setdefault(place_key(one), []).append(
                    (one.latitude, one.longitude))
        self.centres = {place: (median(lat for lat, _lon in found),
                                median(lon for _lat, lon in found))
                        for place, found in spots.items()}
        for key in (CATEGORY, PLACE, CAMERA, LENS):
            if key in self.chosen:
                there = {v for one in media for v in VALUES[key](one)}
                self.choose(key, self.chosen[key] & there)

    def _near(self, media: Media, places: set) -> bool:
        if place_key(media) in places:
            return True
        if not self.radius or media.latitude is None or \
                media.longitude is None:
            return False
        return any(distance_km(*self.centres[place], media.latitude,
                               media.longitude) <= self.radius
                   for place in places if place in self.centres)

    def matches(self, media: Media, skip: str = '') -> bool:
        """Whether a media is shown, but for its text; `skip` is a key or
        a scale left aside, to count what choosing there would give."""
        if self.kind and media.kind != self.kind or \
                media.rating < self.rating and self.rating or \
                self.label and media.label != self.label or \
                self.question and media.uuid not in self.answer:
            return False
        for key, values in self.chosen.items():
            if key == skip:
                continue
            if key == PLACE:
                if not self._near(media, values):
                    return False
            elif values.isdisjoint(VALUES[key](media)):
                return False
        if self.ranges:
            stops = self.stops.get(media.uuid, {})
            for name, (first, last) in self.ranges.items():
                if name != skip and \
                        not first <= stops.get(name, -1) <= last:
                    return False
        return True

    def counts(self, media: Iterable[Media], key: str) -> Counter:
        """How many media each value of a key would show."""
        return Counter(value for one in media if self.matches(one, key)
                       for value in VALUES[key](one))

    def stop_counts(self, media: Iterable[Media], scale: Scale) -> Counter:
        return Counter(
            self.stops[one.uuid][scale.name] for one in media
            if scale.name in self.stops.get(one.uuid, {})
            and self.matches(one, scale.name))


# -- the order ------------------------------------------------------------

TAKEN = 'taken'
SORTS: dict[str, Callable[[Media], object]] = {
    TAKEN: lambda m: m.captured_at,
    'imported': lambda m: m.imported_at,
    'name': lambda m: fold(Path(m.rel_path).name),
    'rating': lambda m: m.rating,
    'place': place_key,
    'size': lambda m: m.size,
}
BEST_FIRST = ('rating',)        # the way they are sorted at first


def ranks(media: list[Media], sort: str, backwards: bool) -> dict[str, int]:
    """The uuid of each media -> its rank. Those of which nothing is known
    (no date, no place) are last either way; equals stay in the order they
    were taken."""
    key = SORTS[sort]
    known = [one for one in media if key(one) != '']
    unknown = [one for one in media if key(one) == '']
    known.sort(key=lambda m: (m.captured_at == '', m.captured_at, m.rel_path))
    known.sort(key=key, reverse=backwards)
    return {one.uuid: rank for rank, one in enumerate(known + unknown)}
