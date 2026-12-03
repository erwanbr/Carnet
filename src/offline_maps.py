# offline_maps.py
#
# Copyright 2026 Erwan Briand
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Maps of a reportage that work without network.

Before leaving, Carnet downloads the OpenStreetMap data of the country
of the reportage from Geofabrik (download.geofabrik.de, made for that:
one file per country or region, updated daily), then makes vector tiles
of it on this computer with tilemaker (the Debian package), in a schema
of its own: water, waterways, land use, roads, railways, buildings,
places, borders. They are kept as an MBTiles file in Carnet's data
folder of this computer (never synchronised) and drawn by libshumate's
vector renderer (see `map_page`).

The country is suggested from what the project knows: the region holding
its pins, tracks and located photos (Geofabrik's index gives each
region's outline), else the countries of its places. Data © the
OpenStreetMap contributors, ODbL. This module does not import GTK.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .transcription import Cancelled, TranscriptionError, _run

INDEX_URL = 'https://download.geofabrik.de/index-v1.json'
INDEX_DAYS = 30                     # kept that long before reading again
FOLDER = 'maps'                     # in Carnet's data folder
USER_AGENT = 'Carnet (reportage notebook)'
ATTRIBUTION = '© OpenStreetMap contributors, ODbL'
MIN_ZOOM, MAX_ZOOM = 4, 14


class MapError(TranscriptionError):
    """No tilemaker, a failed download or build."""


@dataclass
class Extract:
    """A region Geofabrik publishes."""

    id: str
    name: str
    parent: str = ''
    countries: list[str] = field(default_factory=list)   # ISO alpha-2
    url: str = ''
    rings: list[list[tuple[float, float]]] = field(default_factory=list)

    @property
    def bbox(self) -> tuple[float, float, float, float] | None:
        points = [p for ring in self.rings for p in ring]
        if not points:
            return None
        lons = [p[0] for p in points]
        lats = [p[1] for p in points]
        return min(lons), min(lats), max(lons), max(lats)

    def contains(self, lon: float, lat: float) -> bool:
        box = self.bbox
        if box is None or not (box[0] <= lon <= box[2]
                               and box[1] <= lat <= box[3]):
            return False
        inside = False
        for ring in self.rings:         # even-odd: holes count out
            for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
                if (y1 > lat) != (y2 > lat) and \
                        lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
                    inside = not inside
        return inside

    @property
    def area(self) -> float:
        box = self.bbox
        return (box[2] - box[0]) * (box[3] - box[1]) if box else 1e9


def maps_dir(data_dir: Path) -> Path:
    return Path(data_dir) / FOLDER


def parse_index(data: dict) -> list[Extract]:
    found = []
    for feature in data.get('features') or []:
        props = feature.get('properties') or {}
        urls = props.get('urls') or {}
        if not props.get('id') or not urls.get('pbf'):
            continue
        rings = []
        geometry = feature.get('geometry') or {}
        polygons = geometry.get('coordinates') or []
        if geometry.get('type') == 'Polygon':
            polygons = [polygons]
        for polygon in polygons:
            for ring in polygon:
                rings.append([(float(p[0]), float(p[1])) for p in ring])
        found.append(Extract(str(props['id']), str(props.get('name', '')),
                             str(props.get('parent', '')),
                             [str(c).upper() for c in
                              props.get('iso3166-1:alpha2') or []],
                             str(urls['pbf']), rings))
    return found


def load_index(data_dir: Path, fetch: bool = True) -> list[Extract]:
    """Geofabrik's regions (kept a month in the maps' folder)."""
    path = maps_dir(data_dir) / 'geofabrik-index.json'
    fresh = path.is_file() and \
        time.time() - path.stat().st_mtime < INDEX_DAYS * 86400
    if not fresh and fetch:
        path.parent.mkdir(parents=True, exist_ok=True)
        request = urllib.request.Request(INDEX_URL,
                                         headers={'User-Agent': USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                data = response.read()
            json.loads(data)
            partial = path.with_name(f'.{path.name}.part')
            partial.write_bytes(data)
            os.replace(partial, path)
        except (OSError, ValueError) as error:
            if not path.is_file():
                raise MapError(f'Geofabrik index: {error}') from error
    try:
        return parse_index(json.loads(path.read_text()))
    except (OSError, ValueError) as error:
        raise MapError(f'Geofabrik index: {error}') from error


def suggest(extracts: list[Extract], points: Iterable[tuple[float, float]],
            countries: Iterable[str] = ()) -> list[Extract]:
    """The regions to download for a reportage: for each point (lon,
    lat) the smallest region holding it; without points, the countries
    (ISO alpha-2) of its places."""
    chosen: list[Extract] = []
    for lon, lat in points:
        holding = [e for e in extracts if e.contains(lon, lat)]
        if holding:
            best = min(holding, key=lambda e: e.area)
            if best not in chosen:
                chosen.append(best)
    if not chosen:
        wanted = {c.upper() for c in countries}
        for extract in extracts:
            if wanted.intersection(extract.countries) and \
                    extract not in chosen:
                chosen.append(extract)
        # A country, not its sub-regions as well.
        ids = {e.id for e in chosen}
        chosen = [e for e in chosen if e.parent not in ids]
    return chosen


def map_file(data_dir: Path, extract_id: str) -> Path:
    safe = re.sub(r'[^a-z0-9-]', '-', extract_id.lower())
    return maps_dir(data_dir) / f'{safe}.mbtiles'


def installed(data_dir: Path) -> list[Path]:
    return sorted(maps_dir(data_dir).glob('*.mbtiles'))


def tilemaker() -> str | None:
    return os.environ.get('CARNET_TILEMAKER') or shutil.which('tilemaker')


def download(extract: Extract, target: Path,
             progress: Callable[[int, int], None] = lambda _d, _t: None,
             cancel: threading.Event | None = None) -> Path:
    """The region's OpenStreetMap data (a part file, renamed whole)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f'.{target.name}.part')
    request = urllib.request.Request(extract.url,
                                     headers={'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response, \
                open(partial, 'wb') as out:
            total = int(response.headers.get('Content-Length') or 0)
            done = 0
            while chunk := response.read(1024 * 1024):
                if cancel is not None and cancel.is_set():
                    raise Cancelled('download stopped')
                out.write(chunk)
                done += len(chunk)
                progress(done, total)
        if total and done != total:
            raise MapError('the download is incomplete')
        os.replace(partial, target)
    except OSError as error:
        partial.unlink(missing_ok=True)
        raise MapError(str(error)) from error
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return target


def build(source: Path, target: Path, name: str,
          cancel: threading.Event | None = None,
          line: Callable[[str], None] = lambda _l: None) -> Path:
    """Vector tiles of a region's data, by tilemaker (raises MapError)."""
    program = tilemaker()
    if program is None:
        raise MapError('tilemaker is not installed (sudo apt install '
                       'tilemaker)')
    with tempfile.TemporaryDirectory(dir=target.parent,
                                     prefix='.tiles-') as folder:
        config = Path(folder) / 'config.json'
        process = Path(folder) / 'process.lua'
        out = Path(folder) / target.name
        config.write_text(json.dumps(CONFIG | {'settings': CONFIG[
            'settings'] | {'name': name}}))
        process.write_text(PROCESS)
        try:
            _run([program, '--input', str(source), '--output', str(out),
                  '--config', str(config), '--process', str(process)],
                 cancel, line)
        except TranscriptionError as error:
            raise MapError(str(error)) from error
        if not out.is_file():
            raise MapError('tilemaker made no tiles')
        os.replace(out, target)
    return target


class Tiles:
    """An MBTiles file, read (one connection per thread)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._local = threading.local()

    def _db(self) -> sqlite3.Connection:
        db = getattr(self._local, 'db', None)
        if db is None:
            db = sqlite3.connect(f'file:{self.path}?mode=ro', uri=True,
                                 check_same_thread=False)
            self._local.db = db
        return db

    def tile(self, zoom: int, x: int, y: int) -> bytes | None:
        """The tile's protobuf (unzipped), None when there is none."""
        row = self._db().execute(
            'SELECT tile_data FROM tiles WHERE zoom_level = ? AND '
            'tile_column = ? AND tile_row = ?',
            (zoom, x, (1 << zoom) - 1 - y)).fetchone()   # TMS rows
        if row is None:
            return None
        data = bytes(row[0])
        return gzip.decompress(data) if data[:2] == b'\x1f\x8b' else data

    def metadata(self) -> dict[str, str]:
        try:
            return dict(self._db().execute(
                'SELECT name, value FROM metadata').fetchall())
        except sqlite3.Error:
            return {}

    def bounds(self) -> tuple[float, float, float, float] | None:
        try:
            values = [float(v) for v in
                      self.metadata().get('bounds', '').split(',')]
        except ValueError:
            return None
        return tuple(values) if len(values) == 4 else None


# -- tilemaker's schema (Carnet's own) --------------------------------------

CONFIG = {
    'layers': {
        'water': {'minzoom': 6, 'maxzoom': MAX_ZOOM,
                  'simplify_below': 12, 'simplify_level': 0.0003},
        'waterway': {'minzoom': 8, 'maxzoom': MAX_ZOOM},
        'landuse': {'minzoom': 8, 'maxzoom': MAX_ZOOM,
                    'simplify_below': 12, 'simplify_level': 0.0003},
        'roads': {'minzoom': 6, 'maxzoom': MAX_ZOOM,
                  'simplify_below': 12, 'simplify_level': 0.0002},
        'railway': {'minzoom': 9, 'maxzoom': MAX_ZOOM},
        'buildings': {'minzoom': 13, 'maxzoom': MAX_ZOOM},
        'boundaries': {'minzoom': MIN_ZOOM, 'maxzoom': MAX_ZOOM,
                       'simplify_below': 12, 'simplify_level': 0.0003},
        'places': {'minzoom': MIN_ZOOM, 'maxzoom': MAX_ZOOM},
    },
    'settings': {
        'minzoom': MIN_ZOOM, 'maxzoom': MAX_ZOOM, 'basezoom': MAX_ZOOM,
        'include_ids': False, 'compress': 'gzip', 'name': 'Carnet',
        'version': '1', 'description': 'Offline map of a reportage',
        'metadata': {'attribution': ATTRIBUTION},
    },
}

PROCESS = r'''
-- Carnet's offline maps: a small schema of its own.
node_keys = { "place" }

local place_zoom = { country = 4, state = 6, city = 6, town = 8,
                     village = 10, suburb = 12, hamlet = 12 }
local road_zoom = { motorway = 6, trunk = 6, primary = 7, secondary = 9,
                    tertiary = 10, unclassified = 11, residential = 12,
                    track = 12, service = 13, path = 13, footway = 13 }
local road_kind = { motorway = "highway", motorway_link = "highway",
                    trunk = "highway", trunk_link = "highway",
                    primary = "major", primary_link = "major",
                    secondary = "major", secondary_link = "major",
                    tertiary = "minor", unclassified = "minor",
                    residential = "minor", living_street = "minor",
                    road = "minor", service = "service",
                    track = "track", path = "path", footway = "path",
                    cycleway = "path", pedestrian = "path",
                    steps = "path", bridleway = "path" }
local landuse_kind = { forest = "forest", wood = "forest",
                       residential = "urban", commercial = "urban",
                       industrial = "urban", retail = "urban",
                       farmland = "farmland", orchard = "farmland",
                       vineyard = "farmland", meadow = "grass",
                       grass = "grass", grassland = "grass",
                       scrub = "scrub", heath = "scrub", sand = "sand",
                       beach = "sand", desert = "sand", bare_rock = "sand",
                       park = "park", cemetery = "park",
                       nature_reserve = "park", wetland = "wetland" }

function node_function()
  local place = Find("place")
  local zoom = place_zoom[place]
  if zoom then
    Layer("places", false)
    Attribute("kind", place)
    Attribute("name", Find("name"))
    local population = tonumber(Find("population"))
    if population then AttributeNumeric("population", population) end
    if place == "city" and population and population > 1000000 then
      zoom = 4
    end
    MinZoom(zoom)
  end
end

function relation_scan_function()
  if Find("boundary") == "administrative" then
    local level = tonumber(Find("admin_level"))
    if level == 2 or level == 4 then Accept() end
  end
end

function way_function()
  local highway = Find("highway")
  local waterway = Find("waterway")
  local natural = Find("natural")
  local landuse = Find("landuse")
  local leisure = Find("leisure")
  local closed = IsClosed()

  -- borders (from the relations they belong to)
  local lowest = 99
  while true do
    local relation = NextRelation()
    if not relation then break end
    local level = tonumber(FindInRelation("admin_level"))
    if level and level < lowest then lowest = level end
  end
  if lowest <= 4 then
    Layer("boundaries", false)
    AttributeNumeric("admin_level", lowest)
    MinZoom(lowest == 2 and 4 or 7)
  end

  if natural == "water" or landuse == "reservoir" or
     landuse == "basin" or waterway == "riverbank" then
    if closed then
      Layer("water", true)
      MinZoom(Area() > 50000000 and 6 or 10)
    end
    return
  end
  if waterway == "river" or waterway == "canal" or
     waterway == "stream" then
    Layer("waterway", false)
    Attribute("kind", waterway)
    Attribute("name", Find("name"))
    MinZoom(waterway == "stream" and 12 or 8)
    return
  end
  local kind = road_kind[highway]
  if kind then
    Layer("roads", false)
    Attribute("kind", kind)
    Attribute("name", Find("name"))
    Attribute("ref", Find("ref"))
    MinZoom(road_zoom[highway] or 12)
    ZOrder(({highway = 5, major = 4, minor = 3, service = 2,
             track = 1, path = 0})[kind])
    return
  end
  local railway = Find("railway")
  if railway == "rail" then
    Layer("railway", false)
    MinZoom(9)
    return
  end
  if closed and Find("building") ~= "" then
    Layer("buildings", true)
    MinZoom(13)
    return
  end
  local cover = landuse_kind[landuse] or landuse_kind[natural] or
                landuse_kind[leisure]
  if closed and cover then
    Layer("landuse", true)
    Attribute("kind", cover)
    MinZoom(Area() > 20000000 and 8 or 11)
  end
end
'''


# -- how the map looks (for libshumate's vector renderer) -------------------

def style(source: str = 'carnet') -> str:
    """A MapLibre style of the schema above (what libshumate draws)."""
    def fill(layer: str, color: str, kinds: list[str] | None = None,
             minzoom: int = 0) -> dict:
        entry = {'id': f'{layer}-{color}', 'type': 'fill',
                 'source': source, 'source-layer': layer,
                 'minzoom': minzoom, 'paint': {'fill-color': color}}
        if kinds:
            entry['filter'] = ['in', ['get', 'kind'], ['literal', kinds]]
        return entry

    def road(kind: str, color: str, width: list, minzoom: int) -> dict:
        return {'id': f'road-{kind}', 'type': 'line', 'source': source,
                'source-layer': 'roads', 'minzoom': minzoom,
                'filter': ['==', ['get', 'kind'], kind],
                'paint': {'line-color': color,
                          'line-width': ['interpolate', ['linear'],
                                         ['zoom'], *width]}}

    def label(layer: str, kinds: list[str], size: list, minzoom: int,
              color: str = '#333333') -> dict:
        return {'id': f'label-{layer}-{kinds[0]}', 'type': 'symbol',
                'source': source, 'source-layer': layer,
                'minzoom': minzoom,
                'filter': ['in', ['get', 'kind'], ['literal', kinds]],
                'layout': {'text-field': ['get', 'name'],
                           'text-size': ['interpolate', ['linear'],
                                         ['zoom'], *size]},
                'paint': {'text-color': color,
                          'text-halo-color': '#ffffff',
                          'text-halo-width': 1.5}}

    layers = [
        {'id': 'land', 'type': 'background',
         'paint': {'background-color': '#f2efe9'}},
        fill('landuse', '#d8e8c8', ['forest', 'park']),
        fill('landuse', '#e9e5dc', ['urban']),
        fill('landuse', '#eef0d5', ['farmland', 'grass', 'scrub']),
        fill('landuse', '#f5e9c6', ['sand']),
        fill('landuse', '#d4e6e8', ['wetland']),
        fill('water', '#a8cbe6'),
        {'id': 'waterway', 'type': 'line', 'source': source,
         'source-layer': 'waterway',
         'paint': {'line-color': '#a8cbe6',
                   'line-width': ['interpolate', ['linear'], ['zoom'],
                                  8, 0.6, 14, 2.5]}},
        fill('buildings', '#ddd6cc', minzoom=13),
        {'id': 'boundaries', 'type': 'line', 'source': source,
         'source-layer': 'boundaries',
         'paint': {'line-color': '#9e7fa8', 'line-width': 1.2,
                   'line-dasharray': [3, 2]}},
        road('path', '#c9b9a6', [13, 0.5, 14, 1], 13),
        road('track', '#c4a77d', [12, 0.6, 14, 1.2], 12),
        road('service', '#ffffff', [13, 1, 14, 2], 13),
        road('minor', '#ffffff', [11, 0.6, 14, 3], 11),
        road('major', '#fcd9a1', [7, 0.8, 14, 5], 7),
        road('highway', '#f4a86d', [6, 1, 14, 6], 6),
        {'id': 'railway', 'type': 'line', 'source': source,
         'source-layer': 'railway', 'minzoom': 9,
         'paint': {'line-color': '#999999', 'line-width': 1}},
        label('places', ['village', 'suburb', 'hamlet'], [10, 10, 14, 13],
              10),
        label('places', ['town'], [8, 11, 14, 15], 8),
        label('places', ['city'], [5, 11, 14, 18], 5, '#222222'),
        label('places', ['country', 'state'], [4, 12, 8, 16], 4,
              '#6b5b73'),
    ]
    return json.dumps({
        'version': 8,
        'sources': {source: {'type': 'vector', 'minzoom': MIN_ZOOM,
                             'maxzoom': MAX_ZOOM,
                             'tiles': [f'{source}://{{z}}/{{x}}/{{y}}'],
                             'attribution': ATTRIBUTION}},
        'layers': layers,
    })
