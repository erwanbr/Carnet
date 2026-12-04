# geonames.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""The town and country of a position, without network.

GeoNames publishes every place of more than 500 inhabitants
(cities500.zip, CC BY 4.0, download.geonames.org): downloaded once from
the preferences, it is made into a small SQLite file in the folder of
the models (where the reporter keeps what Carnet downloads), then
asked for the nearest place (within 30 km) of a photo's position.
Positions never leave the computer. This module does not import GTK.
"""

from __future__ import annotations

import io
import math
import os
import re
import sqlite3
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from gettext import gettext as _
from pathlib import Path

from .places import country_names

URL = 'https://download.geonames.org/export/dump/cities500.zip'
SIZE = 13_946_007                   # bytes, about
NAME = 'geonames.db'
NEAREST_KM = 30.0
USER_AGENT = 'Carnet (reportage notebook)'
ATTRIBUTION = 'GeoNames (CC BY 4.0)'
# Parts of a town (Paris 01 Louvre), and places gone or abandoned.
SKIPPED = {'PPLX', 'PPLH', 'PPLQ', 'PPLW', 'PPLCH'}


class GeoNamesError(Exception):
    pass


def path_of(data_dir: Path) -> Path:
    return Path(data_dir) / NAME


def available(data_dir: Path) -> bool:
    return path_of(data_dir).is_file()


def make(rows, target: Path) -> int:
    """The SQLite file from GeoNames' lines; returns how many places."""
    partial = target.with_name(f'.{target.name}.part')
    partial.unlink(missing_ok=True)
    db = sqlite3.connect(partial)
    db.execute('CREATE TABLE places (lat REAL, lon REAL, name TEXT, '
               'country TEXT, population INTEGER)')
    count = 0
    batch = []
    for line in rows:
        parts = line.rstrip('\n').split('\t')
        if len(parts) < 15 or parts[6] != 'P':     # populated places
            continue
        if parts[7] in SKIPPED:
            continue
        try:
            batch.append((float(parts[4]), float(parts[5]), parts[1],
                          parts[8], int(parts[14] or 0)))
        except ValueError:
            continue
        if len(batch) >= 5000:
            db.executemany('INSERT INTO places VALUES (?, ?, ?, ?, ?)',
                           batch)
            count += len(batch)
            batch = []
    db.executemany('INSERT INTO places VALUES (?, ?, ?, ?, ?)', batch)
    count += len(batch)
    db.execute('CREATE INDEX places_lat ON places (lat, lon)')
    db.commit()
    db.close()
    os.replace(partial, target)
    return count


def download(data_dir: Path,
             progress: Callable[[int, int], None] = lambda _d, _t: None,
             cancel: threading.Event | None = None) -> int:
    """Download GeoNames' places and keep them; raises GeoNamesError."""
    request = urllib.request.Request(URL, headers={'User-Agent': USER_AGENT})
    buffer = io.BytesIO()
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            total = int(response.headers.get('Content-Length') or SIZE)
            while chunk := response.read(1024 * 1024):
                if cancel is not None and cancel.is_set():
                    raise GeoNamesError('stopped')
                buffer.write(chunk)
                progress(buffer.tell(), total)
        with zipfile.ZipFile(buffer) as archive:
            name = next(n for n in archive.namelist() if n.endswith('.txt'))
            with archive.open(name) as handle:
                lines = io.TextIOWrapper(handle, encoding='utf-8')
                target = path_of(data_dir)
                target.parent.mkdir(parents=True, exist_ok=True)
                return make(lines, target)
    except urllib.error.URLError as error:
        raise GeoNamesError(network_error(error, URL)) from error
    except (OSError, zipfile.BadZipFile, StopIteration,
            sqlite3.Error, UnicodeDecodeError) as error:
        raise GeoNamesError(f'{type(error).__name__}: {error}') from error


def network_error(error: urllib.error.URLError, url: str) -> str:
    """What to tell of a download that failed on the network."""
    if isinstance(error.reason, ssl.SSLCertVerificationError):
        return _('The connection to %s is not trusted: its certificate is '
                 'not the site’s. A proxy, a network filter or a VPN may be '
                 'in the way; try another network.') % \
            urllib.parse.urlparse(url).hostname
    return str(error.reason)


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + \
        math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))


class Gazetteer:
    """The places file, asked (one connection per thread)."""

    def __init__(self, data_dir: Path):
        self.path = path_of(data_dir)
        self._local = threading.local()

    def _db(self) -> sqlite3.Connection:
        db = getattr(self._local, 'db', None)
        if db is None:
            db = sqlite3.connect(f'file:{self.path}?mode=ro', uri=True)
            self._local.db = db
        return db

    def nearest(self, lat: float, lon: float,
                within: float = NEAREST_KM) -> tuple[str, str] | None:
        """(town, ISO country code) of the nearest place, or None. A
        bigger town a little further wins over a hamlet next door."""
        if not self.path.is_file():
            return None
        dlat = within / 111.0
        dlon = within / max(1.0, 111.0 * math.cos(math.radians(lat)))
        rows = self._db().execute(
            'SELECT lat, lon, name, country, population FROM places '
            'WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?',
            (lat - dlat, lat + dlat, lon - dlon, lon + dlon)).fetchall()
        best, score = None, None
        for plat, plon, name, country, population in rows:
            distance = _km(lat, lon, plat, plon)
            if distance > within:
                continue
            # Size counts: a town of 50 000 at 3 km beats a village of 600
            # at 1 km, Paris at 1 km its arrondissement next door; a
            # village close by still beats a city 15 km away.
            weight = (distance + 0.05) / math.sqrt(max(population, 500))
            if score is None or weight < score:
                best, score = (name, country), weight
        return best

    def find(self, text: str) -> tuple[float, float, str] | None:
        """(latitude, longitude, country) of a place named as a project's
        places are: 'Agadez (Niger)', 'Agadez, Niger' or 'Agadez'; the
        most populated place of that name (in that country if given)."""
        if not self.path.is_file() or not text.strip():
            return None
        match = re.fullmatch(r'\s*([^(,]+?)\s*(?:[(,]\s*([^)]+?)\s*\)?)?\s*',
                             text)
        if match is None:
            return None
        name, country = match.group(1), match.group(2) or ''
        codes = [code for code, label in country_names().items()
                 if label.casefold() == country.casefold()] if country \
            else []
        query = ('SELECT lat, lon, country FROM places WHERE name = ? '
                 'COLLATE NOCASE')
        arguments: list = [name]
        if codes:
            query += f' AND country IN ({", ".join("?" * len(codes))})'
            arguments += codes
        row = self._db().execute(query + ' ORDER BY population DESC '
                                 'LIMIT 1', arguments).fetchone()
        return (row[0], row[1], row[2]) if row else None
