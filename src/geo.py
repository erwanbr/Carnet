# geo.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""GPS tracks (GPX) and locating photos with them.

A camera without GPS still knows when each photo was taken; a phone in
the pocket records where it was, when (a GPX track). Matching the times
places the photos. Cameras keep the local time of where they were set,
tracks keep UTC: the camera's time zone (and how late or early its clock
is) links both. This module does not import GTK.
"""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from bisect import bisect_left
from dataclasses import dataclass, field
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import sun

MAX_GAP = timedelta(minutes=10)     # beyond, the track says nothing
GPX_NS = 'http://www.topografix.com/GPX/1/1'
MERGED = 'carnet-track'             # keyword of the track Carnet keeps
SEGMENT_GAP = timedelta(hours=1)    # a new segment in the written GPX
DATE_MARGIN = timedelta(days=1)     # time zones: around the reportage


@dataclass
class Track:
    """A GPS track: points (UTC time, latitude, longitude), waypoints."""

    name: str = ''
    points: list[tuple[datetime, float, float]] = field(default_factory=list)
    waypoints: list[tuple[str, float, float]] = field(default_factory=list)
    merged: bool = False        # the track Carnet keeps (see `merge`)

    @property
    def start(self) -> datetime | None:
        return self.points[0][0] if self.points else None

    @property
    def end(self) -> datetime | None:
        return self.points[-1][0] if self.points else None


def _local(tag: str) -> str:
    return tag.rpartition('}')[2]


def _coordinate(element: ET.Element) -> tuple[float, float] | None:
    try:
        lat = float(element.get('lat'))
        lon = float(element.get('lon'))
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


def _time(element: ET.Element) -> datetime | None:
    for child in element:
        if _local(child.tag) == 'time' and child.text:
            try:
                moment = datetime.fromisoformat(
                    child.text.strip().replace('Z', '+00:00'))
            except ValueError:
                return None
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            return moment.astimezone(timezone.utc)
    return None


def read_gpx(path: str | Path) -> Track:
    """The points of a GPX file (tracks and routes) and its waypoints.

    Raises ValueError if it is not a GPX file.
    """
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError) as error:
        raise ValueError(f'not a GPX file: {error}') from error
    if _local(root.tag) != 'gpx':
        raise ValueError('not a GPX file')
    track = Track()
    for parent in root:
        if _local(parent.tag) in ('metadata', 'trk', 'rte'):
            for child in parent:
                if _local(child.tag) == 'name' and child.text and \
                        not track.name:
                    track.name = child.text.strip()
                if _local(child.tag) == 'keywords' and child.text and \
                        MERGED in child.text:
                    track.merged = True
    track.name = track.name or Path(path).stem
    for element in root.iter():
        kind = _local(element.tag)
        if kind in ('trkpt', 'rtept'):
            where, when = _coordinate(element), _time(element)
            if where and when:
                track.points.append((when, *where))
        elif kind == 'wpt':
            where = _coordinate(element)
            if where:
                name = next((c.text.strip() for c in element
                             if _local(c.tag) == 'name' and c.text), '')
                track.waypoints.append((name, *where))
    track.points.sort(key=lambda point: point[0])
    return track


def _key(moment: datetime) -> int:
    """A point's identity: its time, to the second."""
    return int(moment.timestamp())


NEAR = 1e-5                         # degrees: about a metre, the same place


def _near(a: tuple[float, float], b: tuple[float, float]) -> bool:
    """The same place, to about a metre. Not a rounding: a track written
    by Carnet keeps 7 decimals, and two values on either side of a
    rounding's half (13.512344996 and 13.5123450) are still one place."""
    return abs(a[0] - b[0]) <= NEAR and abs(a[1] - b[1]) <= NEAR


class _Places:
    """Places already known, by a key (a time, a name), to look up near."""

    def __init__(self) -> None:
        self._by: dict = {}

    def add(self, key, lat: float, lon: float) -> None:
        self._by.setdefault(key, []).append((lat, lon))

    def has(self, key, lat: float, lon: float) -> bool:
        return any(_near(where, (lat, lon))
                   for where in self._by.get(key, ()))


@dataclass
class Merge:
    """What importing a track brings."""

    track: Track                # the merged track to keep
    added: int = 0              # new points
    known: int = 0              # points already there
    outside: int = 0            # points out of the reportage's dates
    waypoints: list[tuple[str, float, float]] = field(default_factory=list)


def merge(kept: Track | None, others: Iterable[Track], new: Track,
          first: date | None = None, last: date | None = None,
          places: Iterable[tuple[str, float, float]] = ()) -> Merge:
    """Add a newly imported track to the one Carnet keeps for a project.

    Points already in `kept` (by their time, to the second) or in any
    other track of the project (same time, same place) are not added
    again, so the same export,
    or a later one holding the morning again, can be imported any number
    of times. Only the points between `first` and `last` (the reportage's
    dates, a day around them for time zones) are taken: a phone's export
    may hold weeks. Waypoints already known, as a waypoint or a pin
    (`places`), are not new.
    """
    kept = kept or Track(new.name)
    points = {_key(p[0]): p for p in kept.points}
    elsewhere = _Places()
    for track in others:
        for moment, lat, lon in track.points:
            elsewhere.add(_key(moment), lat, lon)
    low = datetime.combine(first, datetime.min.time()).astimezone() \
        - DATE_MARGIN if first else None
    high = datetime.combine(last, datetime.max.time()).astimezone() \
        + DATE_MARGIN if last else None
    result = Merge(kept)
    for point in new.points:
        key = _key(point[0])
        if (low and point[0] < low) or (high and point[0] > high):
            result.outside += 1
        elif key in points or elsewhere.has(key, *point[1:]):
            result.known += 1
        else:
            points[key] = point
            result.added += 1
    seen = _Places()
    for name, lat, lon in [*kept.waypoints, *places,
                           *(w for t in others for w in t.waypoints)]:
        seen.add(name.strip().casefold(), lat, lon)
    waypoints = list(kept.waypoints)
    for waypoint in new.waypoints:
        name = waypoint[0].strip().casefold()
        if not seen.has(name, *waypoint[1:]):
            seen.add(name, *waypoint[1:])
            waypoints.append(waypoint)
            result.waypoints.append(waypoint)
    result.track = Track(kept.name or new.name,
                         sorted(points.values(), key=lambda p: p[0]),
                         waypoints, merged=True)
    return result


def import_track(stored: Iterable[Track], new: Track,
                 first: date | None = None, last: date | None = None,
                 places: Iterable[tuple[str, float, float]] = ()) -> Merge:
    """Import `new` into a project whose GPS files hold `stored`.

    The tracks Carnet kept (two computers may each have made one) become
    one; the other GPX files of the project are left as they are, their
    points not taken again (see `merge`).
    """
    stored = list(stored)
    current = None
    for older in (t for t in stored if t.merged):
        current = merge(current, [], older).track
    return merge(current, [t for t in stored if not t.merged], new,
                 first, last, places)


def write_gpx(track: Track, path: str | Path) -> None:
    """Write a track as GPX 1.1, marked as the one Carnet keeps."""
    ET.register_namespace('', GPX_NS)

    def tag(name: str) -> str:
        return f'{{{GPX_NS}}}{name}'

    root = ET.Element(tag('gpx'), version='1.1', creator='Carnet')
    metadata = ET.SubElement(root, tag('metadata'))
    ET.SubElement(metadata, tag('name')).text = track.name
    ET.SubElement(metadata, tag('keywords')).text = MERGED
    for name, lat, lon in track.waypoints:
        point = ET.SubElement(root, tag('wpt'), lat=f'{lat:.7f}',
                              lon=f'{lon:.7f}')
        if name:
            ET.SubElement(point, tag('name')).text = name
    trk = ET.SubElement(root, tag('trk'))
    ET.SubElement(trk, tag('name')).text = track.name
    segment, previous = None, None
    for moment, lat, lon in track.points:
        if segment is None or moment - previous > SEGMENT_GAP:
            segment = ET.SubElement(trk, tag('trkseg'))
        previous = moment
        point = ET.SubElement(segment, tag('trkpt'), lat=f'{lat:.7f}',
                              lon=f'{lon:.7f}')
        ET.SubElement(point, tag('time')).text = moment.astimezone(
            timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    ET.indent(root)
    ET.ElementTree(root).write(path, encoding='utf-8', xml_declaration=True)


def camera_to_utc(captured_at: str, utc_offset_minutes: int,
                  clock_error_minutes: int = 0) -> datetime | None:
    """The UTC time of a photo, from the camera's local time.

    `clock_error_minutes` is how far ahead the camera's clock was.
    """
    try:
        moment = datetime.fromisoformat(captured_at)
    except ValueError:
        return None
    moment -= timedelta(minutes=utc_offset_minutes + clock_error_minutes)
    return moment.replace(tzinfo=timezone.utc)


def position_at(points: list[tuple[datetime, float, float]],
                moment: datetime) -> tuple[float, float] | None:
    """Where the track was at `moment` (between its two nearest points),
    or None if it has no point close enough in time."""
    if not points:
        return None
    times = [point[0] for point in points]
    index = bisect_left(times, moment)
    if index < len(points) and times[index] == moment:
        return points[index][1], points[index][2]
    before = points[index - 1] if index > 0 else None
    after = points[index] if index < len(points) else None
    if before and after:
        if after[0] - before[0] > 2 * MAX_GAP:
            nearest = min((before, after), key=lambda p: abs(p[0] - moment))
            if abs(nearest[0] - moment) > MAX_GAP:
                return None
            return nearest[1], nearest[2]
        span = (after[0] - before[0]).total_seconds()
        share = (moment - before[0]).total_seconds() / span if span else 0
        return (before[1] + (after[1] - before[1]) * share,
                before[2] + (after[2] - before[2]) * share)
    nearest = before or after
    if abs(nearest[0] - moment) > MAX_GAP:
        return None
    return nearest[1], nearest[2]


def locate(captured: list[tuple[str, str]], tracks: list[Track],
           utc_offset_minutes: int, clock_error_minutes: int = 0,
           offsets: dict[str, int] | None = None,
           ) -> dict[str, tuple[float, float]]:
    """Positions of photos ((uuid, captured_at) pairs) on the tracks.
    `offsets`: the time zone of those (by uuid) that have their own."""
    offsets = offsets or {}
    points = sorted((p for t in tracks for p in t.points),
                    key=lambda point: point[0])
    found = {}
    for uuid, captured_at in captured:
        moment = camera_to_utc(captured_at,
                               offsets.get(uuid, utc_offset_minutes),
                               clock_error_minutes)
        if moment is None:
            continue
        where = position_at(points, moment)
        if where is not None:
            found[uuid] = (round(where[0], 6), round(where[1], 6))
    return found


def to_locate(media: Iterable, replace: bool = False
              ) -> list[tuple[str, str]]:
    """(uuid, captured_at) of the media a track may place: those without
    a position or, with `replace`, all of them (whatever placed them)."""
    return [(m.uuid, m.captured_at) for m in media
            if m.captured_at and (replace or m.latitude is None)]


def placeable(captured: list[tuple[str, str]], tracks: list[Track],
              utc_offset_minutes: int, clock_error_minutes: int = 0,
              offsets: dict[str, int] | None = None) -> int:
    """How many of `captured` ((uuid, captured_at) pairs) the tracks
    would place: a dry run of `locate`, to offer it."""
    return len(locate(captured, tracks, utc_offset_minutes,
                      clock_error_minutes, offsets))


def local_offset_minutes(day: str | None = None) -> int:
    """This computer's offset from UTC (on `day`, for summer time)."""
    try:
        moment = datetime.fromisoformat(day) if day else datetime.now()
    except ValueError:
        moment = datetime.now()
    offset = moment.replace(hour=12).astimezone().utcoffset()
    return int(offset.total_seconds() // 60) if offset else 0


CountryAt = Callable[[float, float], str]


def _country(country_at: CountryAt | None, latitude: float,
             longitude: float) -> str:
    return country_at(latitude, longitude) if country_at else ''


def country_near(latitude: float, longitude: float,
                 known: Iterable[tuple[float, float, str]],
                 within_km: float = 1000.0) -> str:
    """The country of the nearest of `known` places ((latitude,
    longitude, country)) within `within_km` ('' if none): where the
    reportage said it goes, or where this computer is."""
    best, distance = '', within_km
    for lat, lon, country in known:
        dx = (lon - longitude) * math.cos(math.radians(latitude))
        km = math.hypot(lat - latitude, dx) * 111.2
        if country and km <= distance:
            best, distance = country, km
    return best


def track_offset_minutes(tracks: list[Track],
                         country_at: CountryAt | None = None) -> int | None:
    """The offset from UTC where the tracks were recorded (the place's
    time zone, summer time included, at their first point): the time a
    camera is usually set to. None without points or zone table.
    `country_at` tells the country of a point: without it the nearest
    zone's city decides, and Jersey is nearer Rennes than Paris."""
    points = [p for t in tracks for p in t.points]
    if not points:
        return None
    when, latitude, longitude = min(points, key=lambda point: point[0])
    zone = sun.time_zone(latitude, longitude,
                         _country(country_at, latitude, longitude))
    if zone is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    offset = when.astimezone(zone).utcoffset()
    return int(offset.total_seconds() // 60) if offset is not None else None


@dataclass
class CameraZone:
    """Media whose camera was not on the time of the place."""

    camera: str
    offset: int             # what the camera wrote, minutes from UTC
    place_offset: int       # that of the track, the days of these media
    country: str            # where the track was ('' unknown)
    uuids: set[str] = field(default_factory=set)


def camera_zones(media: Iterable, offsets: dict[str, int],
                 tracks: list[Track], country_at: CountryAt | None = None
                 ) -> list[CameraZone]:
    """The cameras set to another time zone than that of the track where
    it was at that moment (summer time as on that day), each with its
    media. `offsets`: the time zone written in the media (by uuid); those
    without one, or more than a day from the tracks, are left out."""
    points = sorted((p for t in tracks for p in t.points),
                    key=lambda point: point[0])
    times = [point[0] for point in points]
    places: dict[tuple[float, float], tuple] = {}
    found: dict[tuple[str, int, int], CameraZone] = {}
    for item in media:
        offset = offsets.get(item.uuid)
        moment = None if offset is None else \
            camera_to_utc(item.captured_at, offset)
        if moment is None or not points:
            continue
        index = bisect_left(times, moment)
        when, latitude, longitude = min(
            points[max(0, index - 1):index + 1],
            key=lambda point: abs(point[0] - moment))
        if abs(when - moment) > DATE_MARGIN:
            continue
        key = (round(latitude, 1), round(longitude, 1))
        if key not in places:
            country = _country(country_at, latitude, longitude)
            places[key] = (country,
                           sun.time_zone(latitude, longitude, country))
        country, zone = places[key]
        if zone is None:
            continue
        there = int(moment.astimezone(zone).utcoffset().total_seconds()
                    // 60)
        if there != offset:
            found.setdefault((item.camera, offset, there), CameraZone(
                item.camera, offset, there, country)).uuids.add(item.uuid)
    return [found[key] for key in sorted(found)]


def bounds(coordinates: list[tuple[float, float]],
           ) -> tuple[float, float, float, float] | None:
    """(south, west, north, east) around coordinates."""
    if not coordinates:
        return None
    lats = [c[0] for c in coordinates]
    lons = [c[1] for c in coordinates]
    return min(lats), min(lons), max(lats), max(lons)


METRE = 1 / 111_320                 # in degrees of latitude


def simplified(points: list[tuple[float, float]],
               metres: float) -> list[tuple[float, float]]:
    """The same line drawn with fewer points, none further than about
    `metres` from it: a track has one point a second, a map draws them
    all again at each frame."""
    if len(points) < 3:
        return list(points)
    wide = math.cos(math.radians(points[0][0]))
    line = [(lon * wide, lat) for lat, lon in points]
    limit = (metres * METRE) ** 2
    # First those at the same place (a stop), then those on the way of
    # a straight line (Douglas-Peucker, without recursion).
    kept = [0]
    for n in range(1, len(line) - 1):
        x, y = line[kept[-1]]
        if (line[n][0] - x) ** 2 + (line[n][1] - y) ** 2 > limit / 4:
            kept.append(n)
    kept.append(len(line) - 1)
    wanted = {kept[0], kept[-1]}
    parts = [(0, len(kept) - 1)]
    while parts:
        first, last = parts.pop()
        ax, ay = line[kept[first]]
        dx, dy = line[kept[last]][0] - ax, line[kept[last]][1] - ay
        whole = dx * dx + dy * dy
        far, at = limit, 0
        for n in range(first + 1, last):
            px, py = line[kept[n]][0] - ax, line[kept[n]][1] - ay
            along = min(1.0, max(0.0, (px * dx + py * dy) / whole)) \
                if whole else 0.0
            away = (px - along * dx) ** 2 + (py - along * dy) ** 2
            if away > far:
                far, at = away, n
        if at:
            wanted.add(kept[at])
            parts += [(first, at), (at, last)]
    return [points[n] for n in sorted(wanted)]


def km_per_pixel(latitude: float, zoom: float) -> float:
    """How much ground a pixel of the map covers."""
    return 40_075 * math.cos(math.radians(latitude)) / (256 * 2 ** zoom)


def zoom_for(box: tuple[float, float, float, float], width: int,
             height: int) -> float:
    """The map zoom level that shows a box in a widget of this size."""
    south, west, north, east = box
    span_lon = max(east - west, 0.002)
    span_lat = max(north - south, 0.002)
    zoom_lon = math.log2(width * 360 / (256 * span_lon))
    zoom_lat = math.log2(height * 170 / (256 * span_lat))
    return max(2.0, min(16.0, min(zoom_lon, zoom_lat) - 0.3))


def xmp_coordinate(value: float, positive: str, negative: str) -> str:
    """XMP's GPS form: '13,30.720000N'."""
    letter = positive if value >= 0 else negative
    value = abs(value)
    degrees = int(value)
    return f'{degrees},{(value - degrees) * 60:.6f}{letter}'


def local_time(when: datetime, latitude: float, longitude: float,
               country_at: CountryAt | None = None) -> datetime:
    """The time of a track point where it was taken (the place's time
    zone, else this computer's)."""
    return when.astimezone(sun.time_zone(latitude, longitude, _country(
        country_at, latitude, longitude)))


def local_day(when: datetime, latitude: float, longitude: float,
              zones: dict | None = None,
              country_at: CountryAt | None = None) -> str:
    """The day of a track point where it was taken (the place's time
    zone, not the computer's: back home, a day in Niger keeps its
    evening). `zones` caches them by rounded position; `country_at`
    as for `track_offset_minutes`."""
    zones = {} if zones is None else zones
    key = (round(latitude, 1), round(longitude, 1))
    if key not in zones:
        zones[key] = sun.time_zone(latitude, longitude, _country(
            country_at, latitude, longitude))
    zone = zones[key]
    if zone is None or when.tzinfo is None:
        return when.astimezone().date().isoformat()
    return when.astimezone(zone).date().isoformat()
