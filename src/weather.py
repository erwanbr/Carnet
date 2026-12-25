# weather.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The weather forecast of the days to come, where the reporter is.

From Open-Meteo (open-meteo.com: free, without an account), and only
when the reporter turned it on (Preferences › Privacy): the service
then receives a position rounded to a tenth of a degree (about 10 km),
and nothing else. A forecast is kept for three hours (`fresh`). This
module does not import GTK.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from gettext import gettext as _

URL = 'https://api.open-meteo.com/v1/forecast'
USER_AGENT = 'Carnet (reportage notebook)'
KEEP = timedelta(hours=3)
DAYS = 16


class WeatherError(Exception):
    pass


@dataclass
class Forecast:
    """The weather of one day."""

    code: int                   # WMO weather code
    high: float
    low: float
    rain: int | None = None     # chance of rain, %
    wind: float | None = None   # km/h, the strongest of the day


def place_key(latitude: float, longitude: float) -> str:
    """The position sent, rounded (about 10 km), and the cache's key."""
    return f'{round(latitude, 1):.1f},{round(longitude, 1):.1f}'


def parse(data: dict) -> dict[str, Forecast]:
    """Open-Meteo's daily answer, by ISO day."""
    daily = data.get('daily') or {}
    days = daily.get('time') or []
    found = {}
    for index, day in enumerate(days):
        def value(name: str):
            column = daily.get(name) or []
            return column[index] if index < len(column) else None

        code, high, low = (value('weather_code'),
                           value('temperature_2m_max'),
                           value('temperature_2m_min'))
        if code is None or high is None or low is None:
            continue
        rain = value('precipitation_probability_max')
        found[day] = Forecast(int(code), float(high), float(low),
                              None if rain is None else int(rain),
                              value('wind_speed_10m_max'))
    return found


def fetch(latitude: float, longitude: float,
          timeout: float = 15) -> dict[str, Forecast]:
    """The forecast of the next days (raises WeatherError)."""
    lat, lon = place_key(latitude, longitude).split(',')
    query = urllib.parse.urlencode({
        'latitude': lat, 'longitude': lon, 'timezone': 'auto',
        'forecast_days': DAYS,
        'daily': 'weather_code,temperature_2m_max,temperature_2m_min,'
                 'precipitation_probability_max,wind_speed_10m_max'})
    request = urllib.request.Request(f'{URL}?{query}',
                                     headers={'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return parse(json.loads(response.read()))
    except (OSError, ValueError) as error:
        raise WeatherError(str(error)) from error


def to_json(forecasts: dict[str, Forecast], now: datetime) -> str:
    return json.dumps({'at': now.isoformat(),
                       'days': {d: asdict(f) for d, f in forecasts.items()}})


def from_json(text: str) -> tuple[datetime | None, dict[str, Forecast]]:
    try:
        data = json.loads(text) if text else {}
        at = datetime.fromisoformat(data['at']) if data.get('at') else None
        if at is not None and at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)     # an older cache
        days = {day: Forecast(**values)
                for day, values in (data.get('days') or {}).items()}
        return at, days
    except (ValueError, TypeError, KeyError):
        return None, {}


def fresh(at: datetime | None, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    return at is not None and timedelta(0) <= now - at < KEEP


# WMO codes -> (what is said, icon).
def describe(code: int) -> tuple[str, str]:
    if code == 0:
        return _('Clear'), 'weather-clear-symbolic'
    if code in (1, 2):
        return (_('Mainly clear') if code == 1 else _('Partly cloudy'),
                'weather-few-clouds-symbolic')
    if code == 3:
        return _('Overcast'), 'weather-overcast-symbolic'
    if code in (45, 48):
        return _('Fog'), 'weather-fog-symbolic'
    if 51 <= code <= 57:
        return _('Drizzle'), 'weather-showers-scattered-symbolic'
    if 61 <= code <= 67:
        return _('Rain'), 'weather-showers-symbolic'
    if 71 <= code <= 77 or code in (85, 86):
        return _('Snow'), 'weather-snow-symbolic'
    if 80 <= code <= 82:
        return _('Showers'), 'weather-showers-scattered-symbolic'
    if code >= 95:
        return _('Thunderstorm'), 'weather-storm-symbolic'
    return _('Cloudy'), 'weather-overcast-symbolic'
