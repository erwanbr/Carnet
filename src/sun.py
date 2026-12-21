# sun.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""When the sun rises and sets where the reporter is, and the golden
hour, computed on this computer (no network), in the time of the place.

The formulas are NOAA's (solar declination and equation of time), good
to a minute or two. The time zone of a place is the nearest one of the
system's `zone.tab` (each zone with its country and position), among
those of its country when the country is known. This module does not
import GTK.
"""

from __future__ import annotations

import math
import os
import re
import zoneinfo
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from pathlib import Path

RISE_SET = -0.833           # degrees: refraction and the sun's half width
GOLDEN = 6.0                # the golden hour: the sun lower than this


@dataclass
class SunTimes:
    """Local times of a day; None when the sun does not rise or set."""

    sunrise: datetime | None = None
    sunset: datetime | None = None
    golden_until: datetime | None = None     # the morning's golden hour
    golden_from: datetime | None = None      # the evening's
    polar: str = ''                          # 'day' or 'night' if so


def _solar(day: date) -> tuple[float, float]:
    """(declination in degrees, equation of time in minutes) at noon."""
    gamma = 2 * math.pi / 365 * (day.timetuple().tm_yday - 1)
    equation = 229.18 * (
        0.000075 + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma) - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma))
    declination = (
        0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma) + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma))
    return math.degrees(declination), equation


def _hour_angle(latitude: float, declination: float,
                altitude: float) -> float | None:
    """Degrees between noon and the sun at `altitude`; None if it never
    gets there that day."""
    lat, dec = math.radians(latitude), math.radians(declination)
    cosine = (math.sin(math.radians(altitude)) - math.sin(lat)
              * math.sin(dec)) / (math.cos(lat) * math.cos(dec))
    if cosine < -1 or cosine > 1:
        return None
    return math.degrees(math.acos(cosine))


def sun_times(day: date, latitude: float, longitude: float,
              zone: tzinfo | None = None) -> SunTimes:
    """Sunrise, sunset and the golden hour of `day` at a place."""
    zone = zone or timezone.utc
    declination, equation = _solar(day)
    noon = 720 - 4 * longitude - equation       # minutes after 0:00 UTC
    midnight = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)

    def at(minutes: float) -> datetime:
        return (midnight + timedelta(minutes=minutes)).astimezone(zone)

    times = SunTimes()
    rise = _hour_angle(latitude, declination, RISE_SET)
    if rise is None:
        # Above the horizon all day, or never.
        noon_altitude = 90 - abs(latitude - declination)
        times.polar = 'day' if noon_altitude > 0 else 'night'
        return times
    times.sunrise = at(noon - 4 * rise)
    times.sunset = at(noon + 4 * rise)
    golden = _hour_angle(latitude, declination, GOLDEN)
    if golden is not None:
        times.golden_until = at(noon - 4 * golden)
        times.golden_from = at(noon + 4 * golden)
    return times


# -- the time zone of a place -------------------------------------------------

def _coordinate(text: str, degrees: int) -> float:
    """'+1331' or '-0740023' (ISO 6709) in degrees."""
    sign = -1 if text[0] == '-' else 1
    digits = text[1:]
    whole = int(digits[:degrees])
    minutes = int(digits[degrees:degrees + 2])
    seconds = int(digits[degrees + 2:degrees + 4] or 0)
    return sign * (whole + minutes / 60 + seconds / 3600)


def home_places() -> list[tuple[float, float, str]]:
    """(latitude, longitude, country) of this computer's time zone in
    the system's zone table (none if unknown)."""
    name = os.environ.get('TZ', '').lstrip(':')
    if not name:
        try:
            name = os.path.realpath('/etc/localtime').split('zoneinfo/')[-1]
        except OSError:
            name = ''
    return [(lat, lon, country) for country, lat, lon, zone in _zones()
            if zone == name]


@lru_cache(maxsize=1)
def _zones() -> tuple[tuple[str, float, float, str], ...]:
    """(country, latitude, longitude, zone) of the system's zone.tab."""
    for folder in zoneinfo.TZPATH:
        path = Path(folder) / 'zone.tab'
        if not path.is_file():
            continue
        found = []
        for line in path.read_text(encoding='utf-8').splitlines():
            if line.startswith('#') or not line.strip():
                continue
            parts = line.split('\t')
            match = re.fullmatch(r'([+-]\d+)([+-]\d+)', parts[1])
            if len(parts) < 3 or match is None:
                continue
            latitude, longitude = match.groups()
            found.append((parts[0], _coordinate(latitude, 2),
                          _coordinate(longitude, 3), parts[2]))
        return tuple(found)
    return ()


def time_zone(latitude: float, longitude: float,
              country: str = '') -> tzinfo | None:
    """The time zone of a place (None if the system has no table)."""
    zones = _zones()
    if country:
        zones = tuple(z for z in zones if z[0] == country.upper()) or zones
    if not zones:
        return None
    squeeze = math.cos(math.radians(latitude))

    def distance(zone) -> float:
        dx = (zone[2] - longitude + 540) % 360 - 180
        return ((zone[1] - latitude) ** 2 + (dx * squeeze) ** 2)

    try:
        return zoneinfo.ZoneInfo(min(zones, key=distance)[3])
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return None
