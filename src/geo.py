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
from datetime import datetime, timedelta, timezone
from pathlib import Path

MAX_GAP = timedelta(minutes=10)     # beyond, the track says nothing


@dataclass
class Track:
    """A GPS track: points (UTC time, latitude, longitude), waypoints."""

    name: str = ''
    points: list[tuple[datetime, float, float]] = field(default_factory=list)
    waypoints: list[tuple[str, float, float]] = field(default_factory=list)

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
           ) -> dict[str, tuple[float, float]]:
    """Positions of photos ((uuid, captured_at) pairs) on the tracks."""
    points = sorted((p for t in tracks for p in t.points),
                    key=lambda point: point[0])
    found = {}
    for uuid, captured_at in captured:
        moment = camera_to_utc(captured_at, utc_offset_minutes,
                               clock_error_minutes)
        if moment is None:
            continue
        where = position_at(points, moment)
        if where is not None:
            found[uuid] = (round(where[0], 6), round(where[1], 6))
    return found


def local_offset_minutes(day: str | None = None) -> int:
    """This computer's offset from UTC (on `day`, for summer time)."""
    try:
        moment = datetime.fromisoformat(day) if day else datetime.now()
    except ValueError:
        moment = datetime.now()
    offset = moment.replace(hour=12).astimezone().utcoffset()
    return int(offset.total_seconds() // 60) if offset else 0


def bounds(coordinates: list[tuple[float, float]],
           ) -> tuple[float, float, float, float] | None:
    """(south, west, north, east) around coordinates."""
    if not coordinates:
        return None
    lats = [c[0] for c in coordinates]
    lons = [c[1] for c in coordinates]
    return min(lats), min(lons), max(lats), max(lons)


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
